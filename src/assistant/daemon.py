"""Daemon — the product (§1.1). All state and policy live here; clients
are dumb and disposable. Single asyncio process, systemd --user.

Phase 0 handlers: ping, status, cost, doctor (via CLI-local checks),
halt/resume, ack (the §18 <300ms local acknowledgement — pure in-process
code, zero network), ptt.start/stop/result (the release is acknowledged
immediately; the transcript finishes in the background and is fetched with
ptt.result — BUG 6; ptt.result resolves on ANY terminal state of the
requested session, including "superseded / finished without a result",
with an explicit error payload — BUG 6d), ask (governor + cheapest-first
harness; fully functional in mock mode).

Startup recovery (§4.2): outstanding journal intents are reported, never
silently dropped. Cold starts are a Phase-0 bug (§18.6): config, store,
governor and client are resident from boot.
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import signal
import socket as socket_mod
import sys
import tempfile
import threading
import time
import uuid
import warnings
import wave
from contextvars import ContextVar
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode

from . import __version__, agent, board, borrowed, browser, chrome_link, builder, coach, helper, lookup, mailbox, sight, tooluse, tube, workings
from . import capture as capture_mod
from .asr import local_asr_status
from .audio_gateway import AudioGateway, GatewayRefused
from .clipboard import copy_text
from .config import DEFAULTS, Config, load_config, load_humour_profile
from .console import ConsoleService, SessionService
from .containment import configured_discovery_roots, narrow_roots, require_within_roots
from .cost import day_start_iso, iso_now, month_start_iso
from .desk import AREAS as DESK_AREAS
from .desk import LOST_WORDS, SAID_OFTEN, Desk, aloud, join_session
from .desk import VIA as DESK_VIA
from .disclosure import (
    DisclosureService,
    detect_company_command,
    is_instruction,
)
from .gemini_client import GeminiClient, RateLimitError
from .calling import louder, makeup
from .honesty import denies, honest_reply, limits_note, no_path_request, undersold
from .initiative import InitiativeError, InitiativeService, KnockSignal
from .ipc import IpcPrincipal, ipc_peer_principal, serve
from .journal_log import log_event
from .knows import Knows
from .learned import Learned
from .modes import ModeManager
from .offline_queue import CloudQueue
from .organiser import OrganiserService
from .persona import (
    PersonaGovernor,
    TurnContext,
    build_chat_prompt,
    character_note,
    chat_reply_violation,
    in_game,
    checkin_reply,
    daemon_now_stamp,
    manner,
    needs_working_out,
    reads_heavy,
    timeout_fallback_reply,
    turns_that_matter,
    clock_note,
    wit_allowed,
    without_filler,
)
from .phone_service import PhoneService
from .presence import PresenceService
from .safety import clear_halt, is_halted, set_halt
from .showoff import ShowoffError, ShowoffService
from .store import Store
from .voice_shade import tidy
from .transcribe import HEARD_NOTHING, DictationService, live_transcript
from .tts import SESSION_CUE_KIND, STANDARD_ACKS, SpeechResult, SpeechService
from .wake_guard import ATTENDING, CONF_HIGH, OUTCOME_ATTENDING
from .wake_guard import SAMPLE_RATE as WAKE_SAMPLE_RATE

MAX_PTT_WAIT_S = 90.0

#: A verified wake hit's command session is HARD-BOUNDED, like every other
#: capture this daemon opens. The guard's `SilenceLadder` closes it on silence
#: the way dictation does; `[hotword] listen_ceiling_s` is the ceiling that
#: catches a session whose audio never earns a ladder close (continuous noise
#: over the energy floor). It is deliberately short: the owner's command
#: follows their own wake phrase, and a wake session that outlives it is a
#: stuck microphone, not a conversation.
WAKE_LISTEN_CEILING_S = 60.0

#: The longest silence window a WAKE session's ladder may wait before its
#: silent close. `WakeGuard` builds the session's `SilenceLadder` from
#: `[hotword] checkin_after_s`, which ships as a dictation-shaped 30 s: with
#: nothing transcribed on this path (this lane captures no words), the ladder's
#: close — `window + grace_s` — would be 38 s of open microphone per verified
#: hit. The session runner clamps the window to this. It is not a verification
#: threshold and never feeds one; `ecapa_high`, `ecapa_uncertain` and
#: `MIN_WINDOW_S` are untouched by this lane.
WAKE_LISTEN_WINDOW_S = 12.0
#: This much quiet after speech means the request is finished.
WAKE_END_SILENCE_S = 1.0
#: After her name alone: how long she waits for the rest.
WAKE_CALLED_WAIT_S = 6.0


# The fake-device seam. Tests patch capture classes either here (the BUG-6
# habit) or on `assistant.capture`; both must describe exactly what a session
# would really have opened (F17). `_capture_cls` below resolves at call time.
PipeWireCapture = capture_mod.PipeWireCapture
SimulatedCapture = capture_mod.SimulatedCapture
_CAPTURE_ORIGINALS = {"PipeWireCapture": PipeWireCapture,
                      "SimulatedCapture": SimulatedCapture}


def _capture_cls(name: str):
    """The capture class a session would actually construct, seams included.

    A name patched on THIS module wins (and is what the pins assert on); an
    untouched alias defers to `assistant.capture`, so patching there also
    works. Resolving at call time is the point: an import-time binding would
    silently ignore both seams.
    """
    own = getattr(sys.modules[__name__], name, None)
    if own is not None and own is not _CAPTURE_ORIGINALS.get(name):
        return own
    return getattr(capture_mod, name)


def _quiet_voice_gain(head: bytes) -> float:
    """How much to turn up a verified opening before judging silence.

    This laptop's microphone puts speech at peaks of 0.05-0.10, right on the
    silence floor, so most of a sentence counted as a pause. Only the silence
    judgement is scaled; what is transcribed is untouched.
    """
    size = int(WAKE_SAMPLE_RATE * 0.03) * 2
    peaks = sorted(capture_mod.pcm_peak(head[at:at + size])
                   for at in range(0, len(head) - size + 1, size))
    loud = peaks[int(len(peaks) * 0.95)] if peaks else 0.0
    return min(8.0, max(1.0, 0.3 / loud)) if loud > 0 else 1.0


def _louder(frame: bytes, gain: float) -> bytes:
    if gain == 1.0:
        return frame
    samples = array.array("h", frame[:len(frame) // 2 * 2])
    return array.array("h", (max(-32768, min(32767, int(s * gain)))
                             for s in samples)).tobytes()


#: The whole request, nothing around it: "that's all I know" is not a goodbye.
_GOODBYE = re.compile(
    r"^\W*(?:(?:ok|okay|alright|thanks|thank you|(?:tiema|elaria))\W+)*"
    r"(?:(?:that'?s|that is|that'?ll be) (?:all|it|everything)(?: for now)?|stop listening"
    r"|(?:good)?bye(?: bye)?|(?:go to|back to) sleep|we'?re done|i'?m done(?: talking)?)"
    r"(?:\W+(?:thanks|thank you|(?:tiema|elaria)|for now))*\W*$", re.IGNORECASE)


_NEVER_MIND = re.compile(
    r"^\W*(?:(?:ok|okay|oh|no|sorry|actually|(?:tiema|elaria))\W+)*(?:never\s?mind|forget (?:it|that)|nothing|leave it)"
    r"(?:\W+(?:thanks|thank you|(?:tiema|elaria)|then))*\W*$", re.IGNORECASE)


async def _already() -> bool:
    """`_wake_line` waits for a yes; a call that was heard already is one."""
    return True


def _is_verified_attending(result) -> bool:
    """True only for a VERIFIED, high-confidence, scored ATTENDING verdict.

    `WakeGuard._settle` writes one `TriggerRecord` for every verdict, and its
    `as_dict()` copy is the decision itself — not a summary of it. Four
    independent statements must agree before a microphone opens:

    * the record's outcome is ``attending`` (never ``discarded``,
      ``refused_energy_test``, ``stalled`` or ``wake_knock``);
    * its confidence is ``high`` — `ecapa_high` is the only permissive band,
      and an uncertain score is NOT a weak yes;
    * it carries a real `ecapa_score` (an attending record with no score did
      not verify anything);
    * it is not the `--unsafe-energy-test` plumbing flag, which can never open
      command listening.

    A missing or malformed record fails closed: no session, no state change.
    """
    if not isinstance(result, dict):
        return False
    trigger = result.get("trigger")
    if not isinstance(trigger, dict):
        return False
    score = trigger.get("ecapa_score")
    return (trigger.get("outcome") == OUTCOME_ATTENDING
            and trigger.get("confidence") == CONF_HIGH
            and isinstance(score, (int, float)) and not isinstance(score, bool)
            and not trigger.get("unsafe_energy"))


class _WakeStopped(RuntimeError):
    """The wake session was stopped from outside (hotword stop/disable)."""


class _WakeCeiling(RuntimeError):
    """The wake session reached its hard ceiling — it never runs unbounded."""


class _WakeFrameSource:
    """Frames of an OPEN wake session, taken from the always-on capture.

    There is no second `pw-record` here on purpose: the hotword loop already
    owns one, and a second capture over the same microphone would be exactly
    the half-duplex bug this lane must not introduce. The loop offers frames;
    this yields them.

    Three bounds, all fail-closed:
    * `stop` — an external `hotword stop` ends the session at once;
    * `ceiling_s` of AUDIO time — the session can never run unbounded, even
      under audio that never lets the ladder close;
    * a bounded queue — a reader that falls behind makes the session close
      instead of buffering a microphone in RAM.
    """

    def __init__(self, *, stop: asyncio.Event, ceiling_s: float,
                 max_queued: int = 200):        # six seconds
        self.stop = stop
        self.ceiling_s = max(0.1, float(ceiling_s))
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max(2, int(max_queued)))
        self._audio_s = 0.0
        self._closed = False

    def offer(self, frame: bytes) -> bool:
        """Called by the capture loop; never blocks it, never raises.

        Returns False when the session can accept no more audio (it is
        closing, or the reader fell behind) so the caller can stop feeding it.
        """
        if self._closed or not frame:
            return not self._closed
        try:
            self._queue.put_nowait(bytes(frame))
        except asyncio.QueueFull:
            # The session is not keeping up with the microphone: close it
            # rather than hold audio nobody is reading.
            self._closed = True
            self.stop.set()
            return False
        return True

    async def frames(self):
        while True:
            if self.stop.is_set():
                raise _WakeStopped("wake session stopped")
            if self._audio_s >= self.ceiling_s:
                raise _WakeCeiling(f"wake session ceiling {self.ceiling_s:g}s")
            try:
                frame = await asyncio.wait_for(self._queue.get(), timeout=0.5)
            except TimeoutError:
                continue
            if not frame:
                raise _WakeStopped("wake session closed")
            self._audio_s += len(frame) / float(WAKE_SAMPLE_RATE * 2)
            yield frame
            if self._audio_s >= self.ceiling_s:
                raise _WakeCeiling(f"wake session ceiling {self.ceiling_s:g}s")


class ChatTimeout(TimeoutError):
    """A chat turn that hit a deadline — with WHICH deadline attached.

    BUG F / Bug 8: the fallback path must be able to say why it fired, and a
    logged substitution must name the deadline kind ('first_token' = the
    transport produced nothing; 'total' = the generation started but did not
    finish). A TimeoutError without this shape is treated as 'total'.
    """

    def __init__(self, reason: str, waited_s: float):
        super().__init__(f"chat {reason} deadline after {waited_s:.1f}s")
        self.reason = reason
        self.waited_s = waited_s


def _sd_notify(message: str) -> None:
    """Best-effort systemd readiness/watchdog ping (stdlib only)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address)
    except OSError:
        pass


def _int_param(params: dict, name: str) -> int:
    """Coerce a required integer IPC param (BH-K29).

    Bare ``int(params.get(...))`` / ``int(params[...])`` turned a
    client's missing or mistyped id into TypeError/KeyError text on the
    wire. ValueError is the daemon's refusal type — it reaches the user
    as an actionable message and the CLI's exit-2 path.
    """
    value = params.get(name)
    if value is None:
        raise ValueError(f"parameter {name!r} is required (integer)")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"parameter {name!r} must be an integer, got {value!r}") from exc


#: A call stays open for a moment, and people talk to each other in that moment.
_FOR_WHOM = """WAS THAT FOR YOU? The microphone also hears them talking to other people, and noise that comes out as
broken words in odd languages. If the words are plainly one of those, answer with exactly NOT FOR ME and nothing else.
Never guess at a meaning for broken words. If it could be meant for you, in English or Swahili, answer it normally."""

#: Asked for now; one with a time in it is kept by the desk.
_BRIEF_NOW = re.compile(
    r"^\s*(?:(?:hey|ok|okay|(?:tiema|elaria)|please|so|good morning)[\s,.]+)*(?:(?:what(?:'s|\s+is)\s+(?:my|the)|(?:give me|read me|tell me|do)\s+(?:my|the|a))\s+(?:(?:morning|daily)\s+)?brief(?:ing)?|"
    r"brief me|(?:my\s+)?(?:morning|daily)\s+brief(?:ing)?)(?:\s+(?:please|now|today))*[\s.?!]*$", re.IGNORECASE)


class Daemon:
    def __init__(self, config: Config):
        self.config = config
        # Request identity is task-local: concurrent IPC clients must never
        # inherit one another's principal or method. Peer credentials are
        # installed by handle() from SO_PEERCRED, not request params (I5).
        self._ipc_principal: ContextVar[IpcPrincipal | None] = ContextVar(
            f"elaria_ipc_principal_{id(self)}", default=None)
        self._ipc_method: ContextVar[str | None] = ContextVar(
            f"elaria_ipc_method_{id(self)}", default=None)
        #: The WhatsApp message a turn came from; the work it starts inherits it.
        self._phone_turn: ContextVar[str | None] = ContextVar(f"elaria_phone_{id(self)}", default=None)
        # Judged relay sessions (HR-C-4): the transport is injected by
        # whoever constructs browser-link objects; None means relay
        # arming refuses fail-closed (never unjudged).
        self.relay_transport = None
        self._relay_sessions: dict = {}
        config.ensure_dirs()
        self.store = Store(config.db_path)
        from .provider_router import create_provider_router
        self.provider_router = create_provider_router(config, self.store)
        self.governor = PersonaGovernor.from_config(config, load_humour_profile(config))
        self._plain_replies = 0     # replies since she was last allowed a joke
        self.client = GeminiClient(config, self.store)
        self.started_at = iso_now()
        self.started_monotonic = time.monotonic()
        self.mode = "idle"
        # Phase 8 resident hot paths: connectivity, ONE local voice, queue.
        self.mode_manager = ModeManager(config, self.store)
        # Stage B: class mode + the one shared conversation.
        self.presence = PresenceService(config, self.store)
        # `[console] history_limit` is a real setting, not a doc string: the
        # daemon owns the one conversation service and must honour it (BH-I3).
        # A poisoned value falls back here; `validate_config()` names the key.
        history_setting = config.section("console").get("history_limit", 200)
        try:
            history_limit = max(1, int(history_setting))
        except (TypeError, ValueError):
            history_limit = 200
        self.sessions = SessionService(self.store, history_limit=history_limit)
        # TASK K/G1: one owner for capture and playback (F16/F17/F28/F30).
        # The factories read this module's globals at call time on purpose, so
        # the existing fake-device pins (monkeypatched PipeWireCapture) still
        # describe exactly what a session would have opened.
        self.audio = AudioGateway(
            config,
            capture_factory=lambda target, frame_ms, stall: _capture_cls(
                "PipeWireCapture")(target, frame_ms=frame_ms,
                                   stall_timeout_s=stall),
            simulated_factory=lambda frame_ms: _capture_cls(
                "SimulatedCapture")(speech_frames=100_000, frame_ms=frame_ms,
                                    realtime=True))
        self.speech = SpeechService(
            config, self.store, client=self.client,
            # INTERIM online voice: Flare speaks only while actually online. Offline
            # turns are text-only (amendment 2026-10-20) - no cloud call, and the
            # dormant local voice does not take them over either.
            is_online=lambda: self.mode_manager.status(refresh=False).effective_mode
            == "ONLINE",
            presence=self.presence)
        self.cloud_queue = CloudQueue(config, self.store, self.client, self.mode_manager)
        self.dictation = DictationService(
            config, self.store, self.client,
            mode_manager=self.mode_manager, offline_queue=self.cloud_queue)
        self.organiser = OrganiserService(
            config, self.store, self.client, router=self.provider_router)
        from .executor import Executor
        self.executor = Executor(config, self.store)
        from .embeddings import make_embedder
        from .memory import Memory
        self.memory = Memory(self.store, make_embedder(config))
        self._reminder_wake = asyncio.Event()
        self.knows = Knows(config.data_dir / "knows")
        self.learned = Learned(config.data_dir / "learned.json", personal=self.knows.personal)
        self._said_last = (0.0, "")
        self.desk = Desk(config, self.store, on_reminder=self._wake_reminders)
        self.desk.executor = self.executor
        from .errand import ErrandRunner
        from .reach.service import ReachService
        from .reach.surface import InterestingnessGate
        from .safety_journal import DEFAULT_JOURNAL_NAME, JournalLog
        self.safety_journal = JournalLog(config.data_dir / DEFAULT_JOURNAL_NAME)
        self.reach = ReachService(
            config, self.safety_journal,
            is_offline=lambda: self.mode_manager.status(refresh=False).is_offline,
            is_halted=lambda: is_halted(config.socket_path.parent),
        )
        self._reach_interest_gate = InterestingnessGate()
        self.errands = ErrandRunner(
            config, self.store, self.memory,
            client=self.client,
            router=self.provider_router,
            safety_journal=self.safety_journal,
            broadcast=self.broadcast,
            pointer_provider=lambda: self._nus_pointer,
            web_fetch=self.reach.fetch,
            is_offline=lambda: self.mode_manager.status().is_offline,
        )
        from .meeting import MEETING_TRANSCRIPTION_TIMEOUT_S, MeetingService
        self.meetings = MeetingService(
            config, self.store, self.client, mode_manager=self.mode_manager)
        self._meeting_stop_timeout_s = MEETING_TRANSCRIPTION_TIMEOUT_S
        # Event transcriber (Blueprint v2 P0): sibling of meeting mode, not a
        # mutation of it. Capture lives here; transcription may fail — capture
        # may not (see assistant.event).
        from .event import EventService
        self.event_service = EventService(config, self.store, client=self.client)
        # Disclosure awareness: memory may be used, secrets/plans never spoken
        # while company is present, and no owner memory to a guest voice.
        self.disclosure = DisclosureService(config, self.store)
        # Stage D: show-off is the owner's, voiceprint-verified, and grants
        # nothing that survives it. Demo actions are sandboxed at the executor.
        self.showoff = ShowoffService(
            config, self.store, presence=self.presence, sessions=self.sessions)
        # Stage C: the knock. Class mode restricts it to urgent-only; the
        # reason gate — not a budget — decides whether she may speak at all.
        self.initiative = InitiativeService(
            config, self.store, presence=self.presence,
            disclosure=self.disclosure, sessions=self.sessions)
        self.knock_signal = KnockSignal(config)
        # Wake-knock package: the always-on gate. A phrase hit NEVER grants
        # command authority; the guard holds that line (wake_guard.py). The
        # scorer is the hardware-side ECAPA seam; missing = fail closed.
        from .voiceprint import EcapaCommandScorer, load_reference
        from .wake_guard import WakeGuard
        self.wake_guard = WakeGuard(
            settings=config.section("hotword"),
            store=self.store,
            initiative=self.initiative,
            class_mode=lambda: self.presence.status().enabled,
            showoff=self.showoff,
            scorer=EcapaCommandScorer(
                config.section("hotword").get("ecapa_cmd"),
                self._owner_voice(load_reference),
                sample_rate=int(config.section("hotword").get("sample_rate", 16000))),
            phrase=str(config.section("hotword").get("phrase", "Tiema")),
            # SILENCE HOTFIX: the wake path's endpointing ladder shares the
            # one energy floor with dictation — below-floor room/call audio
            # is silence there too, and silence earns no ladder line.
            silence_floor=float(config.section("voice").get(
                "silence_floor", DEFAULTS["voice"]["silence_floor"])))
        self._hotword_task: asyncio.Task | None = None
        self._hotword_wanted = config.section("hotword").get("autostart") is True
        self._restore_settings()
        # Round Z (2026-11-24): the ONE session a verified wake hit may open.
        # `wake_guard.feed()` returns a result only on the frame that closes a
        # verified command window; that result is acted on here (see
        # `_wake_listen_after_feed`). The daemon never opens a second capture
        # for it — `_hotword_loop` yields this loop's frames into the session
        # instead, so half-duplex (`_MutedCapture`, PTT) is inherited, not
        # raced. A busy mic drops the session silently, before any bytes move.
        self._wake_listen_task: asyncio.Task | None = None
        #: Call-then-talk: the answer being worked on, and the early transcriber.
        self._call_task: asyncio.Task | None = None
        self._call_line: asyncio.Future | None = None
        #: Words while they talk, once the voice lock has passed on the start.
        self._call_early = None
        self._call_stranger = self._words_lost = False
        self._call_check: asyncio.Task | None = None
        self._call_line_at = 0.0
        #: In conversation: "called" (after a call was answered) or "button".
        self._caller = None
        self._talk: str | None = None
        #: The switch only asks: the audio loop drops what was being heard.
        self._talk_drop, self._talk_offs = False, 0
        self._talk_left = self._talk_near = self._talk_near_now = self._talk_tone = 0.0
        self._call_until = 0.0
        self._call_checks = 0
        self._wake_listen_stop: asyncio.Event | None = None
        self._wake_listen_source: object | None = None
        self._wake_listen_session_id: str | None = None
        #: Set on the frame where a wake session's watchdog fired, so the stall
        #: is announced once (by the session's closer) rather than twice.
        self._wake_listen_session_stalled = False
        self.console = ConsoleService(
            config, self.store, presence=self.presence, sessions=self.sessions,
            initiative=self.initiative, showoff=self.showoff,
            disclosure=self.disclosure)
        self._meeting: dict | None = None  # {session_id, task, dual, frames}
        # A stopped meeting can still be transcribing while the next meeting
        # is captured; track every in-flight worker rather than one shared bool.
        self._meeting_processing: set[str] = set()
        self._meeting_stop_tasks: set[asyncio.Task] = set()
        self._plan_tasks: dict[int, asyncio.Task] = {}
        # VB-13: early acks wait for the boot warm instead of being silent. The
        # event is set as soon as a warm cycle ends (success, failure, or a
        # posture that never speaks), so it can only ever delay a handler briefly.
        self._ack_cache_ready = asyncio.Event()
        self._warm_running = False
        # True from the moment run() schedules the boot warm until that cycle
        # ends: it covers the instant before the task first runs, so an ack
        # landing there queues behind the warm instead of answering from a cold
        # cache. A daemon driven without run() never sets it and never waits.
        self._warm_pending = False
        self._subscribers: set = set()          # event-stream writers (§3.1)
        self._dictation_task: asyncio.Task | None = None
        self._dictation_session_mode = "narration"
        self._capture_source = None
        self._last_capture_diag: dict | None = None
        # Single-op undo review pilot (owner ruling 2026-11-04): token ->
        # immutable ask. Memory only, single-use, expires (UNDO_ASK_TTL_S).
        self._undo_asks: dict[str, dict] = {}
        self._stop_event: asyncio.Event | None = None
        # BUG6: ptt.stop answers on the release and the session finishes in the
        # background. Processing state is observable through ptt.result/status.
        # BUG 6d (hardware report 2026-10-20): result state is PER SESSION —
        # one terminal event per session id and one slot in _ptt_results. The
        # old single global event was set only while the finishing session was
        # still the daemon's current one, so a finish landing under a changed
        # session id completed silently and its ptt.result waiter parked on an
        # orphaned event (the hardware hang). `_ptt_processing` is derived:
        # True exactly while some released session still has a finisher.
        self._ptt_session_id: str | None = None
        self._ptt_last_session_id: str | None = None
        self._ptt_last_result: dict | None = None
        self._ptt_results: dict[str, dict] = {}
        self._ptt_result_events: dict[str, asyncio.Event] = {}
        self._ptt_finishing: set[str] = set()
        self._ptt_started_at: float | None = None
        self._ptt_released_at: float | None = None
        self._ptt_capture_target: str | None = None
        # WP0 watchdog (§4.2): the last auto-close marker, or None. Status
        # carries it so "why did the mic drop" is answerable without a journal
        # dive (the schema line + persona event remain the durable record).
        self._last_watchdog_close: dict | None = None
        # SILENCE HOTFIX rule 1: the plain-language line the last voice
        # session left for the console ("she heard nothing"), or None. The
        # durable record is the session journal (session.silent_close);
        # this is the surface copy `status`/`console.state` carry.
        self._last_session_line: str | None = None
        self._last_connectivity_mode = self.mode_manager.status(refresh=False).effective_mode
        self._background_tasks: set[asyncio.Task] = set()
        # H.4 probes are passive sensors — kept out of _background_tasks
        # so "await the ack waiters" bookkeeping never swallows them.
        self._probe_tasks: set[asyncio.Task] = set()
        # One bound for every chat call (owner turns and guest turns): a
        # stalled transport must return a spoken fact, never freeze the
        # console (BH-I12).
        # BUG5 half-duplex: capture muted while she is speaking (+ guard)
        self._speaking_until: float = 0.0
        self._speaking_text: str | None = None
        # BUG 6f: cached acks are real playback too. Reserve the gate before
        # scheduling them, and hold it for the actual player's lifetime (not a
        # text-duration estimate). Separate workers survive waiter cancellation:
        # cancelling to_thread cannot stop audio already playing in that thread.
        self._ack_playbacks: set[asyncio.Task] = set()
        # Local TTS work includes synthesis before sound starts. Keep the duplex
        # gate closed for the real worker lifetime; a text-duration estimate can
        # expire while synthesis is still delayed (I4).
        self._speech_playbacks: set[asyncio.Task] = set()
        # Capture state, tracked for the console orb/mic (capture.state on the
        # wire). Transitions are emitted honestly: repeated emissions of the same
        # (state, reason) pair are suppressed.
        from .nus_pointer import GroundingBudget, Pointer, RouterVlmGrounder
        from .nus_surface import NusDispatch
        nus_path = config.section("nus_pointer").get("surface_path", "~/Elaria/ui/quickshell/nus")
        self._nus_surface = NusDispatch(Path(nus_path).expanduser())
        self._nus_state_lock = asyncio.Lock()
        self._orb_task: asyncio.Task | None = None
        self._session_task: asyncio.Task | None = None
        # BUILD-9S: the VLM grounding role routes through the provider router
        # (never an ad-hoc client). Wired only when the owner enables
        # [quota.grounding]; AT-SPI-only default keeps vlm_grounder=None.
        # The router independently requires the owner-verified
        # [quota.providers.<id>] row, so enabling grounding without verifying
        # the provider yields a journaled refusal, never a call.
        grounding_budget = GroundingBudget.from_config(config)
        vlm_grounder = None
        if grounding_budget.enabled and grounding_budget.rpd_cap > 0:
            vlm_grounder = RouterVlmGrounder(
                self.provider_router,
                purpose="nus_pointer.grounding",
                mode=str(getattr(config, "gemini_mode", "mock")),
            )
        self._eye = sight.Eye()
        if self.desk.screen and config.section("desk").get("mouse") is True:
            self.desk.screen.eye = self._eye
        self.helper = helper.Helper(
            config.section("helper"), fetch=self._job_reads,
            owner=str(config.section("disclosure").get("owner_name") or "").strip() or helper.account_name(),
            laptop=self._job_does, ask=self._job_asks,
            browser=(None if config.section("helper").get("browser") is not True else
                     chrome_link.SignedInBrowser(config.socket_path.parent / "chrome.sock")
                     if config.section("helper").get("your_chrome") is True else
                     browser.Browser(config.data_dir / "browser")))
        self.mailbox = None
        if config.section("mail").get("enabled") is True:
            self.mailbox = mailbox.Mailbox(config.socket_path.parent / "mail.sock", config.section("mail").get("read") or [],
                                           personal=self.knows.personal)
            self.desk.inboxes = mailbox.doors(config.section("mail").get("names") or {})
        self.helper.on_wait = self._job_waits
        self.helper.compose = self._job_writes
        self.helper.about = lambda: self.knows._file("about.md")
        self.helper.rules = self.learned.rules
        if self.helper.ready():
            self.helper.coach = coach.Coach(config.data_dir / "lessons.jsonl", personal=self.knows.personal,
                                            share=config.section("helper").get("open_models") is True)
        self.builder = None
        if self.helper.ready():
            self.desk.is_job = helper.is_job
        if self.helper.ready() and self.helper.boxed:
            self.builder = builder.Builder(
                config.data_dir / "arena.json", think=self.helper.coach.think, private=self.knows.personal,
                copy=lambda text: copy_text(text)["copied"], show=lambda url: self.desk._do_url(url, "Arena"),
                downloads=Path.home() / "Downloads", home=self.helper.folder,
                names=lambda: {w for w in agent._words(self.helper.owner) if len(w) > 2})
        if config.section("helper").get("your_files") is True:
            self.helper.library = borrowed.Library(
                self.desk.index, config.section("privacy").get("never_send_to_cloud") or ())
        self.helper.on_step = lambda job, name, error: log_event(
            "helper.step", verdict="refused" if error else "ok",
            detail=f"job={job.number}; {name[:30]}; {error[:70]}")
        self._job_question: asyncio.Future | None = None
        self.helper.brain.note = lambda model, how, took: log_event(
            "helper.thought", verdict=how, detail=f"model={model}; s={took:.1f}")
        self.helper.designer.note = self.helper.brain.note
        if self.helper.coach is not None:
            for mind in filter(None, (self.helper.coach.own, self.helper.coach.open, self.helper.coach.last)):
                mind.note = lambda model, how, took: log_event(
                    "helper.coach", verdict=how, detail=f"model={model}; s={took:.1f}")
        self._translator = agent.Brain(agent.TRANSLATOR if self.helper.ready() else ())
        self._receptionist = agent.Brain(agent.RECEPTION if self.helper.ready() else ())
        self._translator.note = lambda model, how, took: log_event(
            "tooluse.thought", verdict=how, detail=f"model={model}; s={took:.1f}")
        self._nus_pointer = Pointer(
            self._nus_surface,
            config=config,
            store=self.store,
            safety_journal=self.safety_journal,
            is_offline=lambda: self.mode_manager.status().is_offline,
            vlm_grounder=vlm_grounder,
        )
        # Strictly on-demand phone lane (IF-3 owner amendment): idle by default,
        # no persistent sidecar connection, no reconnect loop, no polling.
        self.phone = PhoneService(
            config,
            self.store,
            client=self.client,
            safety_journal=self.safety_journal,
            disclosure=self.disclosure,
            governor=self.governor,
        )
        self._capture_state_last: tuple | None = None
        # When the speech path is dead, capture.state says so (never a calm
        # idle). Held here so live-state emissions after a failure (done
        # callbacks, gate reopen) cannot contradict it. The reason rides the
        # emission; success clears it.
        self._speech_path_dead: str | None = None
        # G.6 latency stages per session: release → final → reply →
        # synth → audible, each a monotonic mark, emitted as latency.table.
        self._stage_marks: dict[str, dict[str, float]] = {}
        self._latency_emitted: set[str] = set()
        # M-4 early dispatch (G.7.3(ii)): chat starts the moment the
        # transcription leg lands — before cleanup/persist. session_id ->
        # (reply task, true dispatch mark). The late gate REUSES the task
        # (exactly one reply per session) or cancels it (echo/veto paths).
        self._early_reply_tasks: dict[str, tuple[asyncio.Task, float]] = {}
        # BUG F / Bug 8 (2026-10-20): the single 4 s total-turn bound is gone.
        # Two deadlines from [gemini]: a streaming first-token deadline (a
        # transport with no first token is dead) and a generous total bound (a
        # generation that started is delivered VERBATIM). Overridable per
        # instance by tests.
        _gem = config.section("gemini")
        self._chat_timeout_s = float(_gem.get("chat_timeout_s", 30.0))
        self._chat_first_token_s = float(_gem.get("chat_first_token_s", 5.0))
        self._load_relationship_state()

    async def broadcast(self, event: dict) -> None:
        line = (json.dumps(event) + "\n").encode()
        # Snapshot subscribers to avoid mutation during iteration
        for writer in list(self._subscribers):
            try:
                writer.write(line)
            except (ConnectionResetError, BrokenPipeError, RuntimeError, OSError):
                # Immediate write failure = real disconnect, prune
                self._subscribers.discard(writer)
                continue
            # Drain in background with timeout; prune only on real disconnect,
            # NOT on silence or slow peer. A slow peer stays subscribed.
            async def _drain(w=writer):
                try:
                    await asyncio.wait_for(w.drain(), timeout=1.0)
                except (ConnectionResetError, BrokenPipeError, RuntimeError, OSError):
                    self._subscribers.discard(w)
                except TimeoutError:
                    # Timeout is NOT a disconnect — keep subscriber for think-time
                    pass
                except Exception as exc:
                    # A drain that fails for any other reason is a real
                    # subscriber failure: drop it and say why, never `pass`.
                    self._subscribers.discard(w)
                    print(f"[assistd] event subscriber dropped: "
                          f"{type(exc).__name__}: {exc}", flush=True)
            self._track_task(asyncio.create_task(_drain()))

    # -- capture.state: transitions for the console orb/mic --------------
    @staticmethod
    def _bound_reason(text) -> str | None:
        """Reason for capture.state, byte-bounded the way the bridge requires."""
        reason = " ".join(str(text or "").split())
        if not reason:
            return None
        while len(reason.encode("utf-8")) > 256:
            reason = reason[: max(1, len(reason) // 2)]
        return reason or None

    async def _emit_capture_state(self, state: str, *, reason: str | None = None) -> None:
        """Broadcast a capture.state event on an ACTUAL transition.

        The console orb and mic read capture.state from the wire; a local
        browser-side mic flag is never the source of truth. Emission is
        transition-based: repeating the last (state, reason) pair is
        suppressed, so the stream carries state changes, not noise.
        Delivery failures are logged and never fatal: capture state is
        advisory, a session must never die because a watcher missed it.
        """
        reason = self._bound_reason(reason)
        key = (state, reason)
        if getattr(self, "_capture_state_last", None) == key:
            return
        was_here, self._capture_state_last = self._orb_up(), key
        if was_here and not self._orb_up():
            self._left_at = time.monotonic()
        # The orb stays while she works on what was just asked.
        await self._show_orb("thinking" if (state, reason) == ("armed", "request heard") else state)
        event = {"event": "capture.state", "state": state}
        if reason:
            event["reason"] = reason
        try:
            await self.broadcast(event)
        except Exception as exc:
            print(f"[assistd] capture.state emit failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)

    #: When she last went from busy to gone.
    _left_at = float("-inf")

    def _orb_up(self) -> bool:
        """Does she look busy: listening, thinking or talking?"""
        last = getattr(self, "_capture_state_last", None)
        return last is not None and (last == ("armed", "request heard") or last[0] in ("verifying", "open", "muted"))

    async def _show_orb(self, state: str, *, again: bool = True) -> None:
        surface = getattr(self, "_nus_surface", None)
        if surface is None or getattr(self, "_nus_surface_state", None) == state:
            return
        self._nus_surface_state = state
        try:
            async with self._nus_state_lock:
                await asyncio.to_thread(surface.state, state)
        except Exception as exc:
            print(f"[assistd] NUS state delivery failed: {type(exc).__name__}", flush=True)
            if again and self._nus_surface_state == state:
                # A busy laptop missed it; without this the orb would stay stuck.
                self._nus_surface_state = None
                if self._orb_task is not None:
                    self._orb_task.cancel()
                # Not one of her tasks: a missing screen must not make her look busy.
                self._orb_task = asyncio.create_task(self._show_orb_later(state))

    def _track_session(self) -> None:
        """She may be up before the desktop is; find it when it comes."""
        async def join() -> None:
            if await join_session():
                log_event("desktop.joined", detail="it came up after her")
                # What the orb missed meanwhile is shown now.
                state = getattr(self, "_capture_state_last", None)
                if state is not None:
                    self._nus_surface_state = None
                    await self._show_orb(state[0])

        self._session_task = asyncio.create_task(join())

    async def _show_orb_later(self, state: str) -> None:
        for _ in range(5):
            await asyncio.sleep(3)
            if self._nus_surface_state is not None:
                return                      # something newer was shown
            await self._show_orb(state, again=False)
            if self._nus_surface.last_state == state:
                return
            if self._nus_surface_state == state:
                self._nus_surface_state = None

    async def _emit_live_capture_state(self, *, reason: str | None = None) -> None:
        """Emit the honest current capture state.

        Used when the half-duplex gate closes: the shell must learn what the
        pipeline actually is — a live or finishing PTT session keeps the mic
        open, a live hotword path keeps it armed, and otherwise the pipeline
        is closed. Repeated emissions are suppressed inside
        _emit_capture_state.
        """
        dead = getattr(self, "_speech_path_dead", None)
        if dead:
            # The speech path is dead; a "live" pick would claim a pipeline
            # that cannot speak. The console must learn that, not a calm idle.
            await self._emit_capture_state("unavailable", reason=dead)
            return
        if (self._dictation_task is not None and not self._dictation_task.done()) \
                or bool(self._ptt_finishing):
            state = "open"
        elif self.wake_guard.armed:
            state = "armed"
        else:
            state = "released"
        await self._emit_capture_state(state, reason=reason)

    def _emit_unmuted_now(self, *, reason: str = "unmuted") -> None:
        """Fire-and-forget: the half-duplex gate just closed — tell the
        shell what the pipeline actually is. Done-callbacks run inside the
        event loop; a failure here is logged, never fatal."""
        try:
            asyncio.ensure_future(self._emit_live_capture_state(reason=reason))
        except Exception as exc:
            print(f"[assistd] unmuted emit failed: {type(exc).__name__}: {exc}",
                  flush=True)

    # -- half-duplex: capture muted while speaking (BUG5) -----------------
    def _set_speaking(self, speaking: bool, *, text: str | None = None) -> None:
        if speaking:
            # Estimate duration from text length: ~150 wpm = 2.5 wps
            words = len((text or "").split())
            est_s = max(0.5, min(10.0, words / 2.5 + 0.3))
            # Guard interval after playback before mic reopens
            guard_s = 0.4
            self._speaking_until = __import__("time").monotonic() + est_s + guard_s
            # text=None means "non-speech output" (e.g. the knock sound):
            # hold the gate without clobbering the last spoken text that
            # _strip_self_echo compares against.
            if text is not None:
                self._speaking_text = text
        else:
            # Keep guard interval even after speak completes
            guard_s = 0.4
            self._speaking_until = __import__("time").monotonic() + guard_s
            # Don't clear text immediately; let guard expire

    def _start_speech_task(self, text: str, *, play: bool = True,
                           session_id: str | None = None) -> asyncio.Task:
        """Start one TTS call; a playing call owns the duplex gate through finish (I4)."""
        if play:
            self._set_speaking(True, text=text)
        # session_id only rides when there is one — speech doubles with the
        # older `speak(text, play=...)` signature stay valid.
        speak_kwargs = {"play": play}
        if session_id:
            speak_kwargs["session_id"] = session_id
        worker = asyncio.create_task(asyncio.to_thread(
            self.speech.speak, text, **speak_kwargs))
        if play:
            self._speech_playbacks.add(worker)

            def finished(task: asyncio.Task) -> None:
                self._speech_playbacks.discard(task)
                self._set_speaking(False, text=text)
                self._emit_unmuted_now()
                self._collect_speech_marks(session_id, task)
                self._consume_task_result(task)

            worker.add_done_callback(finished)
        return worker

    def _stage(self, session_id, name: str, mark: float | None = None) -> None:
        marks = self._stage_marks.setdefault(str(session_id or ""), {})
        marks.setdefault(name, mark if mark is not None else time.monotonic())

    def _collect_speech_marks(self, session_id, task: asyncio.Task) -> None:
        """Fold the speech result's synth/play marks into the stage table
        and emit latency.table once the last leg lands (G.6).

        M-4: a streamed result also carries `first_slice_mark` — the
        first-audible-at-slice stage (G.7.3(i)); for streamed playback the
        `audible` mark rides it (sound starts at the first slice)."""
        try:
            result = task.result()
        except (Exception, asyncio.CancelledError):
            self._emit_latency_table(session_id, final=True)
            return
        synth = getattr(result, "synth_mark", None)
        play = getattr(result, "play_mark", None)
        first = getattr(result, "first_slice_mark", None)
        if synth is not None:
            self._stage(session_id, "synth", synth)
        if play is not None:
            self._stage(session_id, "audible", play)
        if first is not None:
            self._stage(session_id, "first_slice", first)
        self._emit_latency_table(session_id, final=True)

    def _emit_latency_table(self, session_id, *, final: bool = False) -> None:
        sid = str(session_id or "")
        if sid in self._latency_emitted:
            return
        marks = self._stage_marks.get(sid) or {}
        if len(marks) < 2:
            return
        required = ("release", "final", "reply", "synth", "audible")
        if (not final and "reply" in marks
                and "synth" not in marks and "audible" not in marks):
            return   # reply speech still pending — the callback emits
        self._latency_emitted.add(sid)
        # M-4: legs run over every stage present in CHRONOLOGICAL order —
        # streaming breaks the old synth-before-audible assumption (the
        # first slice is audible WHILE synthesis continues). Zero-length
        # legs (coincident marks: streamed audible == first_slice) are
        # skipped; the canonical five keep their names and `missing=`.
        tie = {"release": 0, "final": 1, "reply": 2, "audible": 3,
               "first_slice": 4, "synth": 5}
        order = sorted((m for m in marks if m in tie),
                       key=lambda name: (marks[name], tie[name]))
        legs = []
        for a, b in itertools.pairwise(order):
            delta = round(marks[b] - marks[a], 3)
            if delta == 0:
                continue
            legs.append(f"{a}_to_{b}_s={delta}")
        if "release" in marks and "first_slice" in marks:
            legs.append(f"release_to_first_slice_s="
                        f"{round(marks['first_slice'] - marks['release'], 3)}")
        if "release" in marks and "audible" in marks:
            legs.append(f"release_to_audible_s="
                        f"{round(marks['audible'] - marks['release'], 3)}")
        missing = [m for m in required if m not in marks]
        log_event("latency.table", session_id=sid, verdict="stages",
                  detail="; ".join(legs)
                         + (f"; missing={','.join(missing)}" if missing else ""))
        self._stage_marks.pop(sid, None)

    # -- M-4 early dispatch (G.7.3(ii)): chat at leg-landing ---------------
    def _early_dispatch_reply(self, session_id: str, text: str,
                              params: dict) -> bool:
        """Chat starts the moment the leg lands (mini order M-4).

        Conversation/narration only: the command gate needs cleanup's
        `flagged` verdict, which does not exist at leg-landing. The other
        vetoes the late gate applies (silence, empty, echo-to-empty) are
        checked here identically; the late path REUSES this task (exactly
        one reply per session) and re-checks the echo veto on the cleaned
        text (a late strip-to-empty cancels it).
        """
        sid = str(session_id or "")
        if not sid:
            return False
        if self._dictation_session_mode not in ("conversation", "narration"):
            return False
        stripped = self._strip_self_echo(text)
        if not stripped:
            return False
        # F28 (owner ruling 2026-11-15): the gateway is the SOLE authority for
        # "one utterance, one reply". This used to be a local dict-membership
        # check; a shadow gate proves arbitration in tests while production
        # runs something else, which is the double-reply bug F28 exists to
        # kill. The claim set is the only ledger.
        allowed, why = self.audio.claim_reply(sid)
        if not allowed:
            self._dictate_log("dictate.reply_refused_duplicate",
                              session_id=sid, reason=why)
            return False
        started = time.monotonic()
        self._dictate_log("dictate.reply_generation_start", session_id=sid,
                          early=True)
        log_event("reply.invocation", session_id=sid, verdict="invoked",
                  detail=(f"mode={self._dictation_session_mode}; "
                          f"text_chars={len(stripped)}; "
                          f"speak={bool(params.get('speak', True))}; "
                          f"early=true"))
        self._stage(sid, "reply", started)
        task = asyncio.create_task(self._ask({
            "text": stripped,
            "speak": bool(params.get("speak", True)),
            "session_id": sid,
        }))
        self._early_reply_tasks[sid] = (task, started)
        return True

    def _claim_early_reply(self, session_id: str):
        """Hand over this session's early reply task, if one was dispatched.

        This is a TASK HANDOVER, not a permission: whether a reply may exist at
        all was already decided by `AudioGateway.claim_reply` when the dispatch
        happened (F28, owner ruling 2026-11-15). Popping here is what makes the
        late gate reuse the SAME task instead of starting a second reply.
        """
        return self._early_reply_tasks.pop(str(session_id or ""), None)

    def is_speaking(self) -> bool:
        return bool(self._ack_playbacks or self._speech_playbacks) or (
            time.monotonic() < self._speaking_until) or self.audio.is_playing()

    def speaking_guard_remaining(self) -> float:
        active_playback = bool(self._ack_playbacks or self._speech_playbacks)
        return max(0.4 if active_playback else 0.0,
                   self._speaking_until - time.monotonic())

    def _queue_ack_playback(self, kind: str) -> asyncio.Task:
        """Queue cached audio behind the SAME gate as capture and Live uplink.

        Close synchronously, before the playback worker or a newly started mic
        can run. Only actual worker completion opens the 400 ms tail guard;
        cancelling a fire-and-forget waiter must not reopen the mic while its
        uncancellable thread is still sending audio to the speakers.
        """
        # A cue has no words: text=None holds the duplex gate without
        # clobbering the last spoken sentence used for echo comparisons.
        text = None if kind == SESSION_CUE_KIND else STANDARD_ACKS.get(kind, "")
        self._set_speaking(True, text=text)
        playback = asyncio.create_task(asyncio.to_thread(self.speech.play_ack, kind))
        self._ack_playbacks.add(playback)
        self.audio.start_playback(playback)
        session_id = str(self._ptt_session_id or "")

        def finished(task: asyncio.Task) -> None:
            self._ack_playbacks.discard(task)
            self._set_speaking(False, text=text)
            self._emit_unmuted_now()
            self._consume_task_result(task)

        playback.add_done_callback(finished)

        def log_outcome(result: dict) -> None:
            """Scene-3b sensor: the playback outcome is reported, never
            swallowed — `ack.played`/`ack.failed` carry the player argv and
            any error detail so the next scene reads truth from the journal."""
            played = bool(result.get("played"))
            detail = (f"ack_kind={kind} player={result.get('player') or '-'} "
                      f"argv={' '.join(str(a) for a in (result.get('argv') or [])) or '-'}")
            if not played and result.get("error"):
                detail += f" error={result['error']}"
            log_event("ack.played" if played else "ack.failed",
                      level="info" if played else "warn",
                      session_id=session_id,
                      verdict="played" if played else "failed",
                      detail=detail)

        async def wait_for_playback():
            try:
                result = await asyncio.shield(playback)
            except Exception as exc:
                result = {"played": False, "error": str(exc)}
            # The ack path uses the same voice; a dead ack is a dead path.
            if isinstance(result, dict) and result.get("error") and not result.get("muted"):
                reason = f"voice unavailable (ack {kind}: {result['error']})"
                self._speech_path_dead = reason
                await self.broadcast({"event": "speech.error", "ack_kind": kind,
                                      "error": result["error"]})
                await self._emit_capture_state("unavailable", reason=reason)
            elif not isinstance(result, dict) or not result.get("error"):
                self._speech_path_dead = None
            log_outcome(result if isinstance(result, dict) else {"played": False,
                                                                 "error": "no result"})
            return result

        return self._track_task(asyncio.create_task(wait_for_playback()))

    # -- Phase 8 connectivity / speech helpers --------------------------------
    # BUG5: capture wrapper that mutes while she is speaking + guard
    class _MutedCapture:
        """Wraps a capture source, dropping frames while speaking."""
        def __init__(self, inner, daemon):
            self._inner = inner
            self._daemon = daemon

        def __getattr__(self, name):
            # Diagnostics see through the wrapper (BUG 6): `.target`,
            # `.stalled` and friends describe the REAL capture process.
            if name.startswith("_"):
                raise AttributeError(name)
            return getattr(self._inner, name)

        async def frames(self):
            muted = False
            async for frame in self._inner.frames():
                # Half-duplex: mic muted while she speaks + guard after
                speaking = self._daemon.is_speaking()
                if speaking and not muted:
                    muted = True
                    await self._daemon._emit_capture_state("muted", reason="speaking")
                elif not speaking and muted:
                    muted = False
                    await self._daemon._emit_capture_state("open")
                if speaking:
                    continue
                yield frame
        async def aclose(self):
            await self._inner.aclose()

    def _wrap_muted(self, source):
        return self._MutedCapture(source, self)

    @staticmethod
    def _echo_words(text: str) -> list[str]:
        """Comparison form for echo matching: lowercase, punctuation-free."""
        words = []
        for word in text.split():
            cleaned = "".join(
                ch for ch in word.lower() if ch.isalnum() or ch == "'")
            if cleaned:
                words.append(cleaned)
        return words

    def _strip_self_echo(self, transcript_text: str) -> str:
        """Remove HER OWN WORDS from a transcript; never remove the user's.

        BH-K2: the old _is_echo judged by TIMING (a transcript landing
        inside the ack window was "echo" whatever it said) or by
        filler-phrase resemblance, and _finish_dictation wiped the whole
        text on that basis — real dictation finished within ~1.5 s of an
        ack, or merely containing "how can i help", vanished. Echo is a
        textual claim: the mic heard the words she actually spoke
        (`_speaking_text`). Compare words instead: an exact match or a
        >=2-word contiguous run of her sentence is hers; her words as a
        PREFIX are excised and the user's remainder kept. Timing is not
        consulted: frame-level gating means her audio should never reach
        ASR at all, and when it leaks, the words themselves prove it.
        """
        spoken = self._speaking_text
        if not transcript_text or not spoken:
            return transcript_text
        t_norm = self._echo_words(transcript_text)
        s_norm = self._echo_words(spoken)
        if not t_norm or not s_norm:
            return transcript_text
        if t_norm == s_norm:
            return ""
        if len(t_norm) > len(s_norm) and t_norm[:len(s_norm)] == s_norm:
            # Her sentence, then the user's: walk the raw words, dropping
            # the first len(s_norm) comparable ones, keep the rest verbatim.
            kept: list[str] = []
            seen = 0
            for word in transcript_text.split():
                if seen < len(s_norm):
                    if self._echo_words(word):
                        seen += 1
                    continue
                kept.append(word)
            return " ".join(kept).strip(" .,!?")
        if len(t_norm) >= 2 and any(
                s_norm[i:i + len(t_norm)] == t_norm
                for i in range(len(s_norm) - len(t_norm) + 1)):
            # A fragment of her sentence (mic opened mid-playback). The
            # >=2-word floor keeps BH-I5: "No." answered after she said
            # "No. Not at this hour." is the USER's one-word reply.
            return ""
        return transcript_text

    def _is_echo(self, transcript_text: str) -> bool:
        """True when the transcript is ENTIRELY her own recent speech."""
        return bool(transcript_text) and not self._strip_self_echo(transcript_text)

    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _spawn_probe(self, task: asyncio.Task) -> asyncio.Task:
        self._probe_tasks.add(task)
        task.add_done_callback(self._probe_tasks.discard)
        return task

    def _meeting_mode(self) -> str:
        if self._meeting is not None:
            return "meeting"
        if self._meeting_processing:
            return "processing"
        return "idle"

    def _session_active(self) -> bool:
        return bool((self._dictation_task and not self._dictation_task.done())
                    or self._ptt_processing
                    or self._meeting is not None or self._meeting_processing)

    async def _note_connectivity_transition(self, status) -> None:
        previous = self._last_connectivity_mode
        current = status.effective_mode
        if current == previous:
            return
        self._last_connectivity_mode = current
        await self.broadcast({
            "event": "mode.changed", "from": previous, "to": current,
            "connectivity": status.as_dict(),
        })
        if (status.is_online and previous != "ONLINE"
                and self.config.section("connectivity").get("drain_on_reconnect", True)):
            self._track_task(asyncio.create_task(self._drain_queue_and_announce()))

    #: Good answers take 1.4 s, one in ten over 3. After this long, see if the
    #: internet is still there; gone twice in a row, stop waiting for the answer.
    SLOW_S, LOOK_S, LOST = 5.0, 2.5, 2

    async def _while_connected(self, work):
        """`work`'s answer, or CutOff once the internet has plainly gone."""
        task, look, lost = asyncio.ensure_future(work), None, 0
        try:
            await asyncio.wait({task}, timeout=self.SLOW_S)
            while not task.done():
                if look is None:
                    look = self._track_task(asyncio.create_task(
                        asyncio.to_thread(self.mode_manager.refresh, force=True)))
                await asyncio.wait({task, look}, timeout=self.LOOK_S, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    break
                there = look.done() and look.exception() is None and not look.result().is_offline
                look = None if look.done() else look
                lost = 0 if there else lost + 1
                if lost >= self.LOST:
                    raise CutOff("the internet went while waiting")
                await asyncio.wait({task}, timeout=self.LOOK_S if there else 0.5)
            return task.result()
        finally:
            if not task.done():
                task.cancel()

    #: How long a turn waits for the internet check; then the last answer stands.
    PROBE_WAIT_S = 0.3
    _probing: asyncio.Task | None = None

    async def _connectivity_snapshot(self, *, refresh: bool = True):
        """Connectivity status without letting a TCP health probe block the
        event loop (and therefore the ack/PTT latency path)."""
        look = self._probing
        if refresh:
            # Finding an address has no time limit: with the Wi-Fi gone "delete
            # everything" waited 13 s for this, and needs no internet (2026-12-26).
            if look is None or look.done() or look.get_loop() is not asyncio.get_running_loop():
                look = self._probing = self._track_task(asyncio.create_task(
                    asyncio.to_thread(self.mode_manager.status)))
            await asyncio.wait({look}, timeout=self.PROBE_WAIT_S)
        status = look.result() if refresh and look.done() else self.mode_manager.status(refresh=False)
        await self._note_connectivity_transition(status)
        return status

    async def _apply_pending_mode_switch(self) -> None:
        if self._session_active() or self.mode_manager.pending_preference is None:
            return
        status = await asyncio.to_thread(self.mode_manager.apply_pending_after_session)
        await self._note_connectivity_transition(status)
        await self.broadcast({"event": "status.changed", "mode": self.mode,
                              "connectivity": status.as_dict()})

    async def _drain_queue_and_announce(self) -> dict:
        result = await asyncio.to_thread(self.cloud_queue.drain)
        await self.broadcast({"event": "offline.drained", **result})
        if result.get("done") or result.get("failed") or result.get("awaiting_approval"):
            await self._speak_in_background(result["summary"])
        return result

    async def _speak_in_background(self, text: str) -> dict:
        """Fire-and-forget speech; returns at once with the route metadata."""
        route = self.speech.route(text)
        if not self.config.section("tts").get("enabled", True):
            return {**route, "played": False, "queued": False}
        self._set_speaking(True, text=text)
        self._track_task(asyncio.create_task(self._speak_once(text, route)))
        return {**route, "queued": True}

    async def _speak_once(self, text: str, route: dict):
        """Speak one utterance off-loop; failures become events, never raises.

        ONE implementation for every fire-and-forget speech path. It owns the
        half-duplex flag and clears it in `finally`, so a caller that times out
        can keep waiting on the SAME task instead of starting a second
        synthesis of the same text (BH-I4).
        """
        try:
            worker = self._start_speech_task(
                text, play=True,
                session_id=(route or {}).get("session_id") or None)
            result = await asyncio.shield(worker)
            if getattr(result, "error", None):
                result.muted = True
            if result.error and not route.get("muted"):
                reason = f"voice unavailable ({result.error})"
                self._speech_path_dead = reason
                await self.broadcast({"event": "speech.error", "error": result.error,
                                      **route})
                await self._emit_capture_state("unavailable", reason=reason)
                return result
            self._speech_path_dead = None
            return result
        except Exception as exc:
            reason = f"voice unavailable ({exc})"
            self._speech_path_dead = reason
            await self.broadcast({"event": "speech.error", "error": str(exc), **route})
            await self._emit_capture_state("unavailable", reason=reason)
            return SpeechResult(text=text.strip(), backend="none", voice_id="none",
                                muted=True, error=str(exc))

    @staticmethod
    def _labelled_speech(result, route: dict) -> dict:
        """F33: a reply says what actually reached the ear.

        A 429, a dead backend or a missing player renders LABELLED TEXT — the
        words are still there, the label says text-only, and the reason is
        carried. Never bare silence, and never a claim of speech.
        """
        payload = {**route, **result.as_dict()}
        if payload.get("played"):
            payload["speech_status"] = "spoken"
        elif payload.get("error"):
            payload["speech_status"] = "text-only"
            # `route["muted"]` = voice disabled by preference (read at :1121).
            # `SpeechResult.muted` = nothing was spoken. Same key, two meanings,
            # and `{**route, **result}` lets route win. State the outcome.
            payload["muted"] = True
            payload["speech_reason"] = (
                f"voice unavailable ({payload['error']}) — the reply is shown "
                f"as text and nothing was spoken")
        else:
            payload["speech_status"] = "text-only"
        return payload

    async def _maybe_speak_reply(self, text: str, params: dict) -> dict:
        # Hybrid: try blocking with a short timeout so a fast local render can
        # return its real audio path, but never hang a handler on slow Live TTS
        # (BUG1). On timeout the SAME task keeps running in the background - a
        # second `speak()` would double the audio (BH-I4).
        route = {**self.speech.route(text),
                 "session_id": str(params.get("session_id") or "") or None}
        # F21 (Task L): consent is READ, never spoken. A Yes/No ask has no
        # voice form anywhere in this product, and the No persona line is
        # text too — so this guard is a standing refusal, not a toggle.
        if params.get("consent") is True or params.get("no_speech") is True:
            reason = ("F21 — consent is asked in text only; there is no voiced "
                      "Yes/No prompt, and a No is answered in text")
            self._dictate_log("reply.speech_suppressed", reason=reason)
            return {**route, "played": False, "queued": False,
                    "speech_status": "text-only", "speech_suppressed": reason}
        requested = params.get("speak")
        auto = (requested is None
                and self.config.section("tts").get("speak_replies", False))
        if requested is not True and not auto:
            return {**route, "played": False, "queued": False,
                    "speech_status": "text-only"}
        self._set_speaking(True, text=text)
        task = self._track_task(asyncio.create_task(self._speak_once(text, route)))
        self.audio.start_playback(task)
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=1.5)
        except TimeoutError:
            # Live TTS is slow; the task already owns the speaking flag and
            # will clear it when the real playback finishes. The shell must
            # know the mic is held for the pending reply, not just note it
            # from the speaking flag.
            await self._emit_capture_state("muted", reason="reply pending")
            return {**route, "played": False, "queued": True,
                    "speech_status": "pending",
                    "note": "speech continues in the background (timeout)"}
        return self._labelled_speech(result, route)

    # -- relationship state persists across restarts (§16) -------------------
    def _load_relationship_state(self) -> None:
        raw = self.store.get_state("persona")
        if raw:
            try:
                saved = json.loads(raw)
                self.governor.familiarity = float(saved.get("familiarity", 0.0))
            except (ValueError, TypeError) as exc:
                # A corrupt row is not fatal, but silence would hide it forever.
                print(f"[assistd] relationship state unreadable: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    def _save_relationship_state(self) -> None:
        self.store.set_state(
            "persona", json.dumps({"familiarity": self.governor.familiarity})
        )

    # -- handlers --------------------------------------------------------------
    def _handlers(self) -> dict:
        """The real IPC dispatch table — one place, inspectable by tests.

        BUG A (external submission, 2026-10-20): an instance attribute with
        the same name as a handler method (their `self._hotword_stop` Event
        shadowing `_hotword_stop`) silently resolved `hotword.stop` to a
        non-callable and died with TypeError at dispatch. Every entry here
        must be a *bound method of this instance*; the integrity test calls
        each one by name and fails on exactly that collision.
        """
        return {
            "ping": self._ping,
            "status": self._status,
            "cost": self._cost,
            "tasks": self._tasks,
            "mail": self._mail,
            "ack": self._ack,
            "halt": self._halt,
            "resume": self._resume,
            "ptt.start": self._ptt_start,
            "ptt.stop": self._ptt_stop,
            "ptt.result": self._ptt_result,
            "transcribe.file": self._transcribe_file,
            "index.run": self._index_run,
            "plan.build": self._plan_build,
            "plan.show": self._plan_show,
            "plan.list": self._plan_list,
            "docs.search": self._docs_search,
            "plan.apply": self._plan_apply,
            "review.list": self._review_list,
            "review.decide": self._review_decide,
            "undo": self._undo,
            "undo.prepare": self._undo_prepare,
            "undo.apply": self._undo_apply,
            "verify": self._verify,
            "memory.remember": self._memory_remember,
            "memory.list": self._memory_list,
            "memory.forget": self._memory_forget,
            "memory.recall": self._memory_recall,
            "embed.run": self._embed_run,
            "meeting.start": self._meeting_start,
            "meeting.stop": self._meeting_stop,
            "event.start": self._event_start,
            "event.stop": self._event_stop,
            "event.status": self._event_status,
            "event.edit": self._event_edit,
            "event.rename": self._event_rename,
            "event.export": self._event_export,
            "event.speaker": self._event_speaker,
            "mode.status": self._mode_status,
            "mode.set": self._mode_set,
            "mode.refresh": self._mode_refresh,
            "speech.status": self._speech_status,
            "speech.models": self._speech_models,
            "speech.say": self._speech_say,
            "speech.warm": self._speech_warm,
            "speech.audition": self._speech_audition,
            "speech.select": self._speech_select,
            "queue.list": self._queue_list,
            "queue.drain": self._queue_drain,
            "queue.approve": self._queue_approve,
            "queue.enqueue_external": self._queue_enqueue_external,
            "console.state": self._console_state,
            "knock.list": self._knock_list,
            "knock.raise": self._knock_raise,
            "knock.accept": self._knock_accept,
            "knock.decline": self._knock_decline,
            "knock.later": self._knock_later,
            "knock.ignore": self._knock_ignore,
            "knock.due": self._knock_due,
            "initiative.status": self._initiative_status,
            "hotword.status": self._hotword_status,
            "hotword.start": self._hotword_start,
            "hotword.stop": self._hotword_stop,
            "hotword.purge": self._hotword_purge,
            "talk": self._talk_switch,
            "lock": self._lock_switch,
            "privacy.status": self._privacy_status,
            "privacy.set": self._privacy_set,
            "privacy.toggle": self._privacy_toggle,
            "showoff.status": self._showoff_status,
            "showoff.enter": self._showoff_enter,
            "showoff.exit": self._showoff_exit,
            "showoff.demo": self._showoff_demo,
            "console.say": self._console_say,
            "console.command": self._console_command,
            "console.board": self._console_board,
            "console.act": self._console_act,
            "class.status": self._class_status,
            "class.set": self._class_set,
            "class.toggle": self._class_toggle,
            "reach.fetch": self._reach_fetch,
            "reach.news": self._reach_news,
            "reach.github": self._reach_github,
            "reach.status": self._reach_status,
            "errand.start": self._errand_start,
            "errand.status": self._errand_status,
            "errand.list": self._errand_list,
            "errand.cancel": self._errand_cancel,
            "errand.answer": self._errand_answer,
            "fs.locate": self._fs_locate,
            "file.inspect": self._file_inspect,
            "file.read": self._file_read,
            "ask": self._ask,
            "nus.point": self._nus_point,
            "phone.status": self._phone_status,
            "phone.inbox": self._phone_inbox,
            "phone.notifications": self._phone_notifications,
            "phone.draft": self._phone_draft,
            "phone.drafts": self._phone_drafts,
            "phone.approve": self._phone_approve,
            "phone.reject": self._phone_reject,
            "phone.revoke": self._phone_revoke,
            "relay.arm": self._relay_arm,
            "relay.stop": self._relay_stop,
            "relay.status": self._relay_status,
            "relay.discover": self._relay_discover,
            "relay.recovery": self._relay_recovery,
            "relay.freeze": self._relay_freeze,
            "relay.review": self._relay_review,
            "relay.archive": self._relay_archive,
        }

    def _require_ipc_owner(self) -> IpcPrincipal:
        """Return this request's kernel-authenticated local owner principal (I5)."""
        principal = self._ipc_principal.get()
        if principal is None or principal.uid != os.getuid():
            raise PermissionError(
                "state-changing IPC requires the daemon's authenticated local owner")
        return principal

    # -- judged relay arming (HR-C-4) -----------------------------------------
    #
    # The judge is built once from the daemon's own provider router so
    # quota/ledger counting stays single-sourced. Arming always goes
    # through owner_judgment_policy with the socket's SO_PEERCRED
    # principal; instruction text/clauses come from the (owner-only)
    # request, never from tab/message content. Any refusal — no router,
    # no/invalid settings, judge module unavailable, unproven routes —
    # is returned to the owner as text; judgment NEVER falls back to
    # unjudged relay. Window identity is never invented: window-scoped
    # routes arm only when transport discovery proves both endpoints
    # inside the owner-designated window.

    def _get_relay_transport(self):
        # Discovery and arm both construct the host in worker threads. Keep
        # a single instance; an accidental second client can control the same
        # browser even though only one is retained on the daemon.
        import threading

        lock = self.__dict__.setdefault("_relay_transport_init_lock", threading.Lock())
        with lock:
            return self._get_relay_transport_locked()

    def _get_relay_transport_locked(self):
        """The production browser transport, built once from [relay]
        config and cached on `self.relay_transport` (an embedder- or
        test-injected transport always wins). Construction spawns
        processes / connects sockets, so callers from async handlers
        must run this in a worker thread. Any misconfiguration or
        construction failure refuses arming — never a silent stub."""
        injected = getattr(self, "relay_transport", None)
        if injected is not None:
            return injected
        section = {}
        getter = getattr(getattr(self, "config", None), "relay_section", None)
        if callable(getter):
            try:
                section = getter() or {}
            except Exception:
                section = {}
        kind = section.get("transport")
        host = None
        try:
            if kind == "browser_mcp":
                import shlex

                from .browser_link.browser_mcp_host import BrowserMcpHost
                from .browser_link.mcp_client import McpClient, SubprocessLineTransport
                from .browser_link.transport import ScopedTabTransport

                command = section.get("browser_mcp_server")
                argv = shlex.split(command) if type(command) is str else []
                if not argv:
                    raise PermissionError(
                        "the judge cannot run: relay browser_mcp_server"
                        " not configured (judge_unavailable)")
                host = BrowserMcpHost(McpClient(SubprocessLineTransport(argv)))
            elif kind == "extension":
                from .browser_link.native_host import DaemonChannel
                from .browser_link.transport import ScopedTabTransport

                socket_path = section.get("extension_socket")
                if type(socket_path) is not str or not socket_path:
                    raise PermissionError(
                        "the judge cannot run: relay extension_socket"
                        " not configured (judge_unavailable)")
                host = DaemonChannel(socket_path)
                host.connect()
            else:
                raise PermissionError(
                    "the judge cannot run: relay transport not configured"
                    " (judge_unavailable)")
            # Persist only scoped relay metadata and receipts (not page
            # text), so an interrupted send survives a daemon restart.
            state_dir = getattr(self.config, "state_dir", None)
            if state_dir is None:
                raise PermissionError("relay durable storage is not configured")
            from .browser_link.storage import SQLiteSessionStorage
            from .config import ensure_private_dir

            directory = ensure_private_dir(state_dir)
            storage = SQLiteSessionStorage(directory / "browser-relay.sqlite3")
            transport = ScopedTabTransport(host, storage=storage)
        except Exception as exc:
            close = getattr(host, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            if isinstance(exc, PermissionError):
                raise
            raise PermissionError(
                "the judge cannot run: relay transport construction failed"
                f" ({type(exc).__name__}) (judge_unavailable)") from None
        self.relay_transport = transport
        return transport

    def _relay_poll_interval(self) -> float:
        raw = None
        getter = getattr(getattr(self, "config", None), "relay_section", None)
        if callable(getter):
            try:
                raw = (getter() or {}).get("poll_interval_seconds")
            except Exception:
                raw = None
        if raw is None:
            return 0.5
        if type(raw) not in (int, float) or not 0 < float(raw) <= 60:
            raise ValueError("relay poll_interval_seconds invalid")
        return float(raw)

    def _build_owner_judge(self):
        router = getattr(self, "provider_router", None)
        if router is None:
            raise PermissionError(
                "the judge cannot run: daemon has no provider router"
                " (judge_no_router)")
        try:
            from .owner_judge import JudgeSettings, OwnerJudge
        except Exception:
            raise PermissionError(
                "the judge cannot run: judge module unavailable"
                " (judge_unavailable)") from None
        try:
            settings = JudgeSettings(**self.config.judge_section())
        except (TypeError, ValueError) as exc:
            raise PermissionError(
                f"the judge cannot run: {exc} (judge_settings)") from None
        try:
            return OwnerJudge(router, settings)
        except TypeError:
            raise PermissionError(
                "the judge cannot run: daemon has no provider router"
                " (judge_no_router)") from None

    def _judge_routes(self, params, transport) -> tuple:
        raw = params.get("routes")
        if not isinstance(raw, (list, tuple)) or not raw:
            raise PermissionError(
                "the judge cannot run: no directed routes designated"
                " (judge_route)")
        routes = []
        for pair in raw:
            if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                    or type(pair[0]) is not str or not pair[0]
                    or type(pair[1]) is not str or not pair[1]):
                raise PermissionError(
                    "the judge cannot run: malformed directed route"
                    " (judge_route)")
            routes.append((pair[0], pair[1]))
        window_id = params.get("window_id")
        if window_id is not None:
            try:
                tabs = transport.list_tabs(params["session_id"])
            except Exception:
                raise PermissionError(
                    "the judge cannot run: designated-window tabs cannot"
                    " be proven (judge_route)") from None
            proven = set()
            for tab in tabs or ():
                if (getattr(tab, "window_known", False) is True
                        and getattr(tab, "window_id", None) is not None
                        and str(tab.window_id) == str(window_id)
                        and getattr(tab, "conversation_key", None)):
                    proven.add(tab.conversation_key)
            for src, dst in routes:
                if src not in proven or dst not in proven:
                    raise PermissionError(
                        "the judge cannot run: route endpoint not proven"
                        " in the designated window (judge_route)")
        return tuple(routes)

    def _arm_judged_relay_policy(self, params):
        """(session_id, transport, targets, policy, routes, interval)
        for a judged arm, or PermissionError/ValueError refusal.
        No fallback. Blocking work (transport construction,
        discovery) — async callers run this via to_thread."""
        if not isinstance(params, dict):
            raise ValueError("relay arm params must be an object")
        session_id = params.get("session_id")
        if type(session_id) is not str or not session_id:
            raise ValueError("session_id is required")
        self._require_ipc_owner()
        ttl = params.get("ttl_seconds")
        if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("an explicit positive ttl_seconds is required")
        transport = self._get_relay_transport()
        # The real browser adapters still use pilot-dependent site facts.
        # Require fresh, owner-authenticated attestation for exactly these
        # designated tabs; fixture transports never confer such evidence.
        from .browser_link.transport import ScopedTabTransport
        if isinstance(transport, ScopedTabTransport):
            from .browser_link.browser_mcp_host import BrowserMcpHost
            from .browser_link.native_host import DaemonChannel
            from .browser_link.pilot import validate_pilot_attestation

            host = getattr(transport, "_host", None)
            backend = ("browser_mcp" if type(host) is BrowserMcpHost else
                       "extension" if type(host) is DaemonChannel else None)
            if backend is None:
                raise PermissionError("unverified browser transport (pilot_required)")
            if params.get("auto_add_authorized") is True:
                raise PermissionError("new tabs require their own owner pilot attestation (pilot_required)")
            try:
                validate_pilot_attestation(params.get("pilot_evidence"), backend=backend,
                                           targets=params.get("targets"))
            except (TypeError, ValueError) as exc:
                raise PermissionError(f"{exc} (pilot_required)") from None
        interval = self._relay_poll_interval()
        judge = self._build_owner_judge()
        try:
            from .hands.core import ConversationTarget, InstructionClause, OwnerInstructions
            from .owner_judge import owner_judgment_policy
        except Exception:
            raise PermissionError(
                "the judge cannot run: judge module unavailable"
                " (judge_unavailable)") from None
        raw_instructions = params.get("instructions")
        if not isinstance(raw_instructions, dict):
            raise ValueError("instructions are required")
        clauses = []
        for clause in raw_instructions.get("clauses") or ():
            if not isinstance(clause, dict):
                raise ValueError("malformed instruction clause")
            clauses.append(InstructionClause(
                source_conversation_key=clause.get("source_conversation_key"),
                condition=clause.get("condition"),
                action=clause.get("action"),
                terms=tuple(clause.get("terms") or ()),
            ))
        instructions = OwnerInstructions(
            instruction_id=raw_instructions.get("instruction_id"),
            text=raw_instructions.get("text"),
            clauses=tuple(clauses),
        )
        routes = self._judge_routes(params, transport)
        allow_new = params.get("allow_new_routes", False)
        if type(allow_new) is not bool:
            raise ValueError("allow_new_routes must be a boolean")
        # Owner accepts part-by-part judgment for over-one-call
        # messages at arm time (C `allow_multipart`); default off
        # holds such messages as judge_multipart. Never widened
        # per-message after arming.
        allow_multipart = params.get("allow_multipart", False)
        if type(allow_multipart) is not bool:
            raise ValueError("allow_multipart must be a boolean")
        limits = {}
        for key in ("ttl_seconds", "max_messages", "max_per_minute",
                    "authorized_window_id", "authorized_profile_id",
                    "auto_add_authorized", "auto_route_to", "auto_route_from"):
            if key in params:
                limits[key] = params[key]
        if params.get("window_id") is not None \
                and "authorized_window_id" not in limits:
            limits["authorized_window_id"] = params["window_id"]
        # Pass `allow_multipart` explicitly only when this judge
        # build supports it (C 45dee9d+); older factories would leak
        # it through **limits into RelayPolicy and fail every arm.
        # An owner request for multipart against an older judge is
        # an honest refusal, never a silent downgrade.
        try:
            import inspect as _inspect

            supports_multipart = (
                "allow_multipart"
                in _inspect.signature(owner_judgment_policy).parameters)
        except (TypeError, ValueError):
            supports_multipart = True
        if allow_multipart and not supports_multipart:
            raise PermissionError(
                "the judge cannot run: multipart judgment is"
                " unsupported by this judge (judge_unavailable)")
        multipart_kw = (
            {"allow_multipart": allow_multipart} if supports_multipart else {})
        policy = owner_judgment_policy(
            judge, instructions, self._require_ipc_owner(), routes,
            allow_new_routes=allow_new, **multipart_kw, **limits)
        targets = []
        for raw_target in params.get("targets") or ():
            if not isinstance(raw_target, dict):
                raise ValueError("malformed relay target")
            extra = {}
            if raw_target.get("window_id") is not None:
                extra["window_id"] = raw_target["window_id"]
            if raw_target.get("profile_id") is not None:
                extra["profile_id"] = raw_target["profile_id"]
            targets.append(ConversationTarget(
                tab_id=raw_target.get("tab_id"),
                origin=raw_target.get("origin"),
                conversation_key=raw_target.get("conversation_key"),
                **extra,
            ))
        return session_id, transport, tuple(targets), policy, routes, interval

    async def _relay_arm(self, params):
        try:
            armed = await asyncio.to_thread(
                self._arm_judged_relay_policy, params)
        except (PermissionError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        session_id, transport, targets, policy, routes, interval = armed
        sessions = getattr(self, "_relay_sessions", None)
        if sessions is None:
            sessions = self._relay_sessions = {}
        if session_id in sessions:
            return {"ok": False, "error": "relay session already armed"}
        try:
            from .hands.core import OwnerScopedRelay
        except Exception:
            return {"ok": False,
                    "error": "the judge cannot run: relay unavailable"
                             " (judge_unavailable)"}
        # Publish startup before launching blocking designation/baselining so
        # status and Stop can see it, and concurrent arms cannot overwrite it.
        starting = {"relay": None, "transport": transport, "session_id": session_id,
                    "task": None, "stop_event": asyncio.Event(), "state": "starting"}
        sessions[session_id] = starting
        startup = asyncio.create_task(asyncio.to_thread(
            OwnerScopedRelay.start, transport, session_id, targets, policy,
            owner_armed=True, routes=routes))
        try:
            relay = await asyncio.shield(startup)
        except asyncio.CancelledError:
            # A worker thread cannot be cancelled. Latch immediately and have
            # a detached task stop any relay it eventually returns.
            starting["stop_event"].set()
            latch = getattr(transport, "latch_stop", None)
            if callable(latch):
                latch(session_id, "owner_stop")
            async def clean_startup():
                try:
                    late = await startup
                    await asyncio.to_thread(late.stop, "owner_stop")
                except Exception:
                    pass
                if sessions.get(session_id) is starting:
                    sessions.pop(session_id, None)
            asyncio.create_task(clean_startup())
            raise
        except Exception as exc:
            if sessions.get(session_id) is starting:
                sessions.pop(session_id, None)
            if isinstance(exc, (PermissionError, ValueError)):
                return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": f"relay startup failed ({type(exc).__name__})"}
        if sessions.get(session_id) is not starting or starting["stop_event"].is_set():
            await asyncio.to_thread(relay.stop, "owner_stop")
            return {"ok": False, "error": "relay stopped during startup"}
        from .browser_link.transport import ScopedTabTransport
        pilot_status = ("owner_attested_not_independently_verified"
                        if isinstance(transport, ScopedTabTransport) else "fixture_or_injected")
        entry = {
            "relay": relay,
            "pilot_status": pilot_status,
            "transport": transport,
            "session_id": session_id,
            "task": None,
            "stop_event": asyncio.Event(),
            "state": "armed",
            "interval": interval,
            "last_tick": None,
            "last_sync": None,
            "last_sync_error": None,
            "last_deferred": None,
            "latch_error": None,
            "allow_multipart": params.get("allow_multipart") is True,
            "error": None,
        }
        sessions[session_id] = entry
        task = asyncio.create_task(self._relay_loop(session_id))
        entry["task"] = task
        background = getattr(self, "_background_tasks", None)
        if isinstance(background, set):
            background.add(task)
            task.add_done_callback(background.discard)
        return {"ok": True, "session_id": session_id, "state": "armed",
                "targets": len(targets), "pilot_status": pilot_status}

    async def _relay_loop(self, session_id):
        """Drive one armed relay: poll (+ authorized-tab sync when the
        arm-time policy opted in) off the event loop, until the
        coordinator reports a terminal tick, the owner stops the
        session, or the daemon shuts down. Terminal ticks
        (paused/stopped/expired, uncertain sends included) end the
        loop and are recorded in status — never retried blindly."""
        sessions = getattr(self, "_relay_sessions", None) or {}
        entry = sessions.get(session_id)
        if not isinstance(entry, dict):
            return
        relay = entry.get("relay")
        if relay is None:
            return
        stop_event = entry.get("stop_event")
        if stop_event is None:
            stop_event = entry["stop_event"] = asyncio.Event()
        interval = entry.get("interval") or 0.5
        entry["state"] = "running"
        while session_id in sessions and not stop_event.is_set():
            try:
                tick = await asyncio.to_thread(relay.poll_once)
            except Exception as exc:  # coordinator blew up: record, stop looping
                if stop_event.is_set():
                    break
                entry["state"] = "failed"
                entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
                break
            if stop_event.is_set():
                # Stopped while this poll was in flight (the worker
                # thread cannot be cancelled): discard the tick. A
                # click already dispatched is uncertain by definition
                # and must never be recorded here as a success.
                break
            if isinstance(tick, dict):
                t_status, t_detail = tick.get("status"), tick.get("detail", "")
            else:
                t_status = getattr(tick, "status", None)
                t_detail = getattr(tick, "detail", "")
            entry["last_tick"] = {
                "status": str(t_status),
                "detail": str(t_detail)[:200],
                "at": time.time(),
            }
            # A judge budget/time deferral (`judge_deferred`) is
            # NONTERMINAL only while the coordinator itself is still
            # active: the same message is re-presented on a later
            # poll and the judge resumes its remembered parts. If
            # the coordinator already stopped/advanced past it
            # (active False), fail closed as paused — never invent
            # a resume the coordinator cannot honor.
            deferred_resumable = (
                t_detail == "judge_deferred"
                and t_status in ("waiting", "paused")
                and getattr(relay, "active", False) is True)
            if t_detail == "judge_deferred":
                entry["last_deferred"] = {
                    "status": str(t_status),
                    "resumable": deferred_resumable,
                    "at": time.time(),
                }
            # "waiting" (source still streaming) is NONTERMINAL: the
            # coordinator dispatches nothing for that tick and the
            # message completes on a later poll. Terminal statuses
            # (paused/stopped/expired, uncertain sends included) end
            # the loop; anything unknown fails safe as paused.
            if t_status not in ("idle", "processed", "waiting") \
                    and not deferred_resumable:
                entry["state"] = (
                    t_status if t_status in ("paused", "stopped", "expired")
                    else "paused")
                break
            policy = getattr(relay, "policy", None)
            if getattr(policy, "auto_add_authorized", False) is True:
                try:
                    entry["last_sync"] = await asyncio.to_thread(
                        relay.sync_authorized_tabs)
                    entry["last_sync_error"] = None
                except Exception as exc:
                    entry["last_sync_error"] = (
                        f"{type(exc).__name__}: {exc}"[:200])
                    if getattr(relay, "active", True) is False:
                        entry["state"] = "stopped"
                        break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
        if entry.get("state") == "running":
            entry["state"] = "stopped"
        # Unexpected coordinator exceptions or terminal ticks may not have
        # latched the underlying transport. Stop it before the store-wide
        # lease is released, and retain status for the owner.
        if not stop_event.is_set():
            terminal_state = entry.get("state")
            await self._stop_relay_entry(entry, reason="owner_stop", drain_timeout=5.0)
            entry["state"] = terminal_state
        entry["task"] = None

    async def _stop_relay_entry(self, entry, reason="owner_stop", *,
                                drain_timeout=5.0):
        """Latch immediately, notify off-loop bounded, then drain.

        Order matters because thread-cancellation cannot stop a
        worker inside `poll_once` (asyncio.to_thread):

        1. IMMEDIATE local latches on the event loop (nonblocking):
           entry state + stop event, and the transport's in-memory
           `latch_stop` when available — every thread fails closed
           at its next gate from this instant.
        2. Coordinator stop + transport durable/host stop in a
           worker thread (`asyncio.to_thread`), awaited with a
           bounded wait. These calls can block (the fallback
           DaemonChannel stop waits on the same lock as an
           in-flight socket request, up to its timeout); they must
           never block the event loop. A timeout leaves the local
           latches engaged while the thread finishes.
        3. Cancel the loop task and drain it bounded; a worker
           that outlives the drain is already latched out, and its
           tick is discarded by the loop — never a success.
        """
        relay = entry.get("relay") if isinstance(entry, dict) else entry
        transport = None
        session_id = None
        if isinstance(entry, dict):
            entry["state"] = "stopping"
            event = entry.get("stop_event")
            if event is not None:
                event.set()
            transport = entry.get("transport")
            session_id = entry.get("session_id")
        if transport is None:
            transport = getattr(self, "relay_transport", None)
        latch = getattr(transport, "latch_stop", None)
        if callable(latch) and session_id:
            try:
                latch(session_id, reason)
            except Exception:
                pass  # off-loop durable stop below still engages it

        def _stop_sync():
            stop = getattr(relay, "stop", None)
            if callable(stop):
                try:
                    stop(reason)
                except TypeError:
                    try:
                        stop()
                    except Exception:
                        pass
                except Exception:
                    pass
            transport_stop = getattr(transport, "stop", None)
            if callable(transport_stop) and session_id:
                try:
                    transport_stop(session_id)
                except Exception:
                    pass  # local latches already engaged; best-effort

        try:
            await asyncio.wait_for(
                asyncio.to_thread(_stop_sync), timeout=drain_timeout)
        except TimeoutError:
            if isinstance(entry, dict):
                entry["latch_error"] = "stop_latch_timeout"
        except Exception:
            pass  # local latches already engaged; drain proceeds
        if isinstance(entry, dict):
            event = entry.get("stop_event")
            if event is not None:
                event.set()
            task = entry.get("task")
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True),
                        timeout=drain_timeout,
                    )
                except TimeoutError:
                    pass  # latched worker may outlive the drain bound
            entry["state"] = "stopped"
            entry["task"] = None

    async def _close_relay_transport(self):
        transport = getattr(self, "relay_transport", None)
        if transport is None:
            return
        host = getattr(transport, "_host", None)
        close = getattr(host, "close", None) or getattr(transport, "close", None)
        if callable(close):
            try:
                await asyncio.wait_for(asyncio.to_thread(close), timeout=5.0)
            except Exception:
                pass

    async def _shutdown_relay_sessions(self, *, drain_timeout=5.0):
        sessions = getattr(self, "_relay_sessions", None) or {}
        for entry in list(sessions.values()):
            await self._stop_relay_entry(
                entry, reason="shutdown", drain_timeout=drain_timeout)
        await self._close_relay_transport()

    async def _relay_stop(self, params):
        self._require_ipc_owner()
        session_id = params.get("session_id") if isinstance(params, dict) else None
        if type(session_id) is not str or not session_id:
            return {"ok": False, "error": "session_id is required"}
        sessions = getattr(self, "_relay_sessions", None) or {}
        entry = sessions.pop(session_id, None)
        if entry is None:
            return {"ok": False, "error": "unknown relay session"}
        if isinstance(entry, dict) and not entry.get("session_id"):
            entry["session_id"] = session_id
        await self._stop_relay_entry(entry, reason="owner_stop")
        return {"ok": True, "session_id": session_id, "state": "stopped"}

    async def _relay_discover(self, params):
        """Owner-initiated listing of candidates, never designation or send."""
        self._require_ipc_owner()
        session_id = params.get("session_id") if isinstance(params, dict) else None
        offset = params.get("offset", 0) if isinstance(params, dict) else 0
        limit = params.get("limit", 20) if isinstance(params, dict) else 20
        if (type(session_id) is not str or not session_id or len(session_id) > 128
                or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 20):
            return {"ok": False, "error": "invalid discovery parameters"}
        try:
            transport = await asyncio.to_thread(self._get_relay_transport)
            entries = await asyncio.to_thread(transport.list_tabs, session_id)
            if type(entries) not in (list, tuple) or len(entries) > 4096:
                raise ValueError("malformed tab inventory")
            rows = []
            for entry in entries[offset:offset + limit]:
                tab_id = getattr(entry, "tab_id", None)
                if type(tab_id) is not int or tab_id < 0:
                    raise ValueError("malformed tab identity")
                origin = getattr(entry, "origin", None)
                key = getattr(entry, "conversation_key", None)
                window = getattr(entry, "window_id", None)
                known = getattr(entry, "window_known", False) is True
                rows.append({
                    "tab_id": tab_id,
                    "origin": origin if type(origin) is str and len(origin) <= 512 else None,
                    "conversation_key": key if type(key) is str and len(key) <= 128 else None,
                    "window_known": known and type(window) is int and window >= 0,
                    "window_id": window if known and type(window) is int and window >= 0 else None,
                })
        except Exception as exc:
            return {"ok": False, "error": f"tab discovery unavailable ({type(exc).__name__})"}
        return {"ok": True, "tabs": rows, "total": len(entries),
                "next_offset": offset + limit if offset + limit < len(entries) else None,
                "candidate_only": True, "identity_may_be_stale": True}

    def _relay_recovery_transport(self):
        """Open persisted metadata without starting or connecting a browser."""
        transport = getattr(self, "relay_transport", None)
        if transport is not None:
            if not callable(getattr(transport, "recovery_inventory", None)):
                raise RuntimeError("relay recovery unavailable for this transport")
            return transport
        state_dir = getattr(getattr(self, "config", None), "state_dir", None)
        if state_dir is None:
            raise RuntimeError("relay durable storage is not configured")
        from pathlib import Path

        from .browser_link.storage import SQLiteSessionStorage
        from .browser_link.transport import ScopedTabTransport

        path = Path(state_dir) / "browser-relay.sqlite3"
        if not path.exists():
            raise RuntimeError("no durable relay metadata exists")
        # No browser client is created: inventory and local durable stop
        # use metadata only. This cannot notify a separate browser worker.
        return ScopedTabTransport(object(), storage=SQLiteSessionStorage(path))

    async def _relay_recovery(self, params):
        self._require_ipc_owner()
        if not isinstance(params, dict):
            return {"ok": False, "error": "params must be an object"}
        session_id = params.get("session_id")
        if session_id is not None and (type(session_id) is not str or
                                       not session_id or len(session_id) > 128):
            return {"ok": False, "error": "invalid session_id"}
        try:
            transport = await asyncio.to_thread(self._relay_recovery_transport)
            inventory = await asyncio.to_thread(
                transport.recovery_inventory, session_id,
                fanout_offset=params.get("fanout_offset", 0),
                batch_offset=params.get("batch_offset", 0),
                fanout_id=params.get("fanout_id"),
                destination_offset=params.get("destination_offset", 0),
                limit=params.get("limit", 20), archived=params.get("archived", False))
        except Exception as exc:
            return {"ok": False, "error": f"recovery inventory unavailable ({type(exc).__name__})"}
        result = {"ok": True, **inventory}
        # Count limits alone do not bound long legacy identifiers. Avoid
        # oversized IPC replies and tell the owner how to narrow the page.
        if len(json.dumps(result).encode("utf-8")) > 60_000:
            return {"ok": False, "error": "recovery page too large; reduce limit and select a fanout"}
        return result

    async def _relay_freeze(self, params):
        """Owner-requested durable Stop and interrupted-send classification.

        This never retries, clears uncertainty, or authorizes another send.
        A separate browser worker may not receive an immediate Stop signal.
        """
        self._require_ipc_owner()
        session_id = params.get("session_id") if isinstance(params, dict) else None
        if type(session_id) is not str or not session_id or len(session_id) > 128:
            return {"ok": False, "error": "session_id is required"}
        if params.get("confirm") is not True:
            return {"ok": False, "error": "explicit confirmation is required"}
        if session_id in (getattr(self, "_relay_sessions", None) or {}):
            return {"ok": False, "error": "stop the active relay first"}
        try:
            transport = await asyncio.to_thread(self._relay_recovery_transport)
            # Do not silently create a stopped session for a typo.
            snapshot = await asyncio.to_thread(transport.status, session_id)
            if snapshot.get("state") == "UNBOUND":
                # Bindings can be explicitly released while the durable
                # fan-out/receipt history still needs owner review.
                prior = await asyncio.to_thread(transport.recovery_inventory, session_id)
                if not prior.get("fanouts") and not prior.get("batches"):
                    return {"ok": False, "error": "unknown relay session"}
            await asyncio.to_thread(transport.stop, session_id, "owner_recovery")
            def classify_frozen():
                # Stop is latched before waiting; classification must not race
                # a still-running coordinator in this or another process.
                transport.acquire_coordinator_lease(session_id)
                try:
                    recovered = transport.recover_inflight(session_id)
                    return recovered, transport.recovery_inventory(session_id)
                finally:
                    transport.release_coordinator_lease(session_id)
            recovered, inventory = await asyncio.to_thread(classify_frozen)
        except Exception as exc:
            return {"ok": False, "error": f"recovery freeze incomplete ({type(exc).__name__})",
                    "stop_may_have_applied": True}
        result = {"ok": True, "session_id": session_id, "state": "stopped",
                  "recovered_attempts": recovered[:20],
                  "recovered_attempts_total": len(recovered), **inventory,
                  "browser_stop_not_guaranteed": True}
        if len(json.dumps(result).encode("utf-8")) > 60_000:
            return {"ok": True, "session_id": session_id, "state": "stopped",
                    "recovered_attempts_total": len(recovered),
                    "inventory_omitted": "page too large; use recovery with a smaller limit",
                    "browser_stop_not_guaranteed": True}
        return result

    async def _relay_review(self, params):
        self._require_ipc_owner()
        session_id = params.get("session_id") if isinstance(params, dict) else None
        fanout_id = params.get("fanout_id") if isinstance(params, dict) else None
        if (type(session_id) is not str or not session_id or len(session_id) > 128
                or type(fanout_id) is not str or not fanout_id or len(fanout_id) > 128):
            return {"ok": False, "error": "session_id and fanout_id are required"}
        if params.get("confirm") is not True:
            return {"ok": False, "error": "explicit confirmation is required"}
        if session_id in (getattr(self, "_relay_sessions", None) or {}):
            return {"ok": False, "error": "stop the active relay first"}
        try:
            transport = await asyncio.to_thread(self._relay_recovery_transport)
            await asyncio.to_thread(transport.review_fanout, session_id, fanout_id)
        except Exception as exc:
            return {"ok": False, "error": f"review not recorded ({type(exc).__name__})"}
        return {"ok": True, "session_id": session_id, "fanout_id": fanout_id,
                "owner_reviewed": True, "delivery_proven": False,
                "automatic_retry_safe": False}

    async def _relay_archive(self, params):
        self._require_ipc_owner()
        session_id = params.get("session_id") if isinstance(params, dict) else None
        fanout_id = params.get("fanout_id") if isinstance(params, dict) else None
        if (type(session_id) is not str or not session_id or len(session_id) > 128
                or type(fanout_id) is not str or not fanout_id or len(fanout_id) > 128):
            return {"ok": False, "error": "session_id and fanout_id are required"}
        if params.get("confirm") is not True:
            return {"ok": False, "error": "explicit confirmation is required"}
        if session_id in (getattr(self, "_relay_sessions", None) or {}):
            return {"ok": False, "error": "stop the active relay first"}
        try:
            transport = await asyncio.to_thread(self._relay_recovery_transport)
            await asyncio.to_thread(transport.archive_fanout, session_id, fanout_id)
        except Exception as exc:
            return {"ok": False, "error": f"archive not completed ({type(exc).__name__})"}
        return {"ok": True, "session_id": session_id, "fanout_id": fanout_id,
                "archived": True, "delivery_proven_by_archive": False,
                "automatic_retry_safe": False}

    async def _relay_status(self, params):
        self._require_ipc_owner()
        wanted = params.get("session_id") if isinstance(params, dict) else None
        sessions = getattr(self, "_relay_sessions", None) or {}
        out = []
        # Status awaits off-loop snapshots; a concurrent Stop may remove an
        # entry while those awaits run. Iterate a stable list, not the dict.
        for session_id, entry in list(sessions.items()):
            if wanted is not None and session_id != wanted:
                continue
            if isinstance(entry, dict):
                relay = entry.get("relay")
                task = entry.get("task")
                coordinator = None
                delivery = None
                status_fn = getattr(relay, "status", None)
                if callable(status_fn):
                    try:
                        snapshot = await asyncio.wait_for(asyncio.to_thread(status_fn), timeout=2.0)
                        if isinstance(snapshot, dict):
                            coordinator = {key: snapshot.get(key) for key in (
                                "state", "reason", "judgment_routes", "deferred_judgments")}
                    except Exception:
                        pass  # unknown is never reported as a working route
                transport = entry.get("transport")
                transport_status = getattr(transport, "status", None)
                if callable(transport_status):
                    try:
                        snapshot = await asyncio.wait_for(
                            asyncio.to_thread(transport_status, session_id), timeout=2.0)
                        if isinstance(snapshot, dict) and snapshot.get("session_id") == session_id:
                            attempts = snapshot.get("attempts")
                            if isinstance(attempts, dict) and all(
                                    type(attempts.get(key)) is int and attempts[key] >= 0
                                    for key in ("confirmed", "refused", "uncertain", "dispatched")):
                                delivery = {key: attempts[key] for key in (
                                    "confirmed", "refused", "uncertain", "dispatched")}
                    except Exception:
                        pass  # unavailable status must not be guessed
                out.append({
                    "session_id": session_id,
                    "state": entry.get("state", "armed"),
                    "targets": len(getattr(relay, "bindings", ()) or ()),
                    "loop_running": bool(task is not None and not task.done()),
                    "coordinator": coordinator,
                    "delivery_attempts": delivery,
                    "last_tick": entry.get("last_tick"),
                    "last_sync": entry.get("last_sync"),
                    "last_sync_error": entry.get("last_sync_error"),
                    "last_deferred": entry.get("last_deferred"),
                    "latch_error": entry.get("latch_error"),
                    "allow_multipart": entry.get("allow_multipart") is True,
                    "pilot_status": entry.get("pilot_status", "unknown"),
                    "error": entry.get("error"),
                    "poll_interval_seconds": entry.get("interval"),
                })
            else:  # legacy bare-relay entry (defensive)
                out.append({
                    "session_id": session_id,
                    "state": "armed",
                    "targets": len(getattr(entry, "bindings", ()) or ()),
                    "loop_running": False,
                    "coordinator": None,
                    "delivery_attempts": None,
                    "last_tick": None,
                    "last_sync": None,
                    "last_sync_error": None,
                    "last_deferred": None,
                    "latch_error": None,
                    "allow_multipart": False,
                    "error": None,
                    "poll_interval_seconds": None,
                })
        return {"ok": True, "sessions": out}

    async def handle(self, method: str, params: dict, writer=None) -> dict:
        principal_token = method_token = None
        if writer is not None:
            principal = ipc_peer_principal(writer)
            if principal.uid != os.getuid():
                raise PermissionError(
                    "IPC peer UID does not match the daemon's local owner")
            principal_token = self._ipc_principal.set(principal)
            method_token = self._ipc_method.set(method)
        try:
            handlers = self._handlers()
            if method == "events.subscribe":
                if writer is not None:
                    self._subscribers.add(writer)
                events_list = [
                    "session.started", "transcript.interim",
                    "session.checkin", "session.offline",
                    "transcript.final", "session.ended",
                    "transcript.echo_suppressed",
                    "live.uplink_gated", "live.output_audio",
                    "live.output_transcript", "live.duplex",
                    "ptt.result",
                    "mode.changed", "offline.drained",
                    "speech.error", "conversation.message",
                    "class.changed", "knock.raised",
                    "knock.accepted", "knock.changed", "error",
                    "capture.levels", "capture.state",
                    "errand.started", "errand.step",
                    "errand.paused", "errand.question_resolved",
                    "errand.completed", "errand.cancelled",
                    "draft.pending", "draft.resolved",
                ]
                reply_payload: dict = {"subscribed": True, "events": events_list}
                if bool(params.get("console_replay")):
                    reply_payload["console_replay"] = True
                    if writer is not None:
                        replay_task = asyncio.create_task(
                            self._replay_console_drafts(writer)
                        )
                        self._background_tasks.add(replay_task)
                        replay_task.add_done_callback(self._background_tasks.discard)
                return reply_payload
            handler = handlers.get(method)
            if handler is None:
                raise ValueError(f"unknown method '{method}' — supported: "
                                 f"{', '.join(sorted(handlers))}, events.subscribe")
            return await handler(params)
        finally:
            if method_token is not None:
                self._ipc_method.reset(method_token)
            if principal_token is not None:
                self._ipc_principal.reset(principal_token)

    async def _execute_point(
        self,
        query: str,
        *,
        explicit_target: str | None = None,
        consent_via: str = "ask",
        purpose: str = "nus_pointer.grounding",
        require_explicit_flag: bool = False,
        allow_local_frame: bool = False,
    ):
        """Shared read-only point skill used by ask/console/voice and `nus.point`."""
        from .nus_pointer import (
            DISABLED_REFUSAL,
            UNAUTHORIZED_REFUSAL,
            PointOutcome,
        )
        from .observation import NOT_FOUND

        settings = self.config.section("nus_pointer")

        def permitted() -> bool:
            return (
                settings.get("enabled") is True
                and not is_halted(self.config.socket_path.parent)
                and (not require_explicit_flag or allow_local_frame is True)
            )

        if settings.get("enabled") is not True:
            reply = UNAUTHORIZED_REFUSAL if require_explicit_flag else DISABLED_REFUSAL
            return PointOutcome(
                pointed=False,
                reply=reply,
                query=query,
                target_name=str(explicit_target or ""),
                refusal="unauthorized" if require_explicit_flag else "disabled",
            )
        if not permitted():
            return PointOutcome(
                pointed=False,
                reply=UNAUTHORIZED_REFUSAL,
                query=query,
                target_name=str(explicit_target or ""),
                refusal="unauthorized",
            )
        try:
            return await self._nus_pointer.point_instruction(
                query,
                explicit_target=explicit_target,
                reduced_motion=settings.get("reduced_motion") is True,
                permitted=permitted,
                purpose=purpose,
                consent_via=consent_via,
                config=self.config,
                store=self.store,
                safety_journal=self.safety_journal,
                is_offline=lambda: self.mode_manager.status().is_offline,
            )
        except Exception as exc:
            print(f"[assistd] NUS observation failed: {type(exc).__name__}", flush=True)
            return PointOutcome(
                pointed=False,
                reply=NOT_FOUND,
                query=query,
                target_name=str(explicit_target or ""),
                refusal="failed",
            )

    async def _nus_point(self, params: dict) -> dict:
        self._require_ipc_owner()
        if self.showoff.status().get("active"):     # BUG-B9: same rule as REACH
            raise PermissionError("pointing is disabled during show-off mode")
        name = params.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 140:
            raise ValueError("expected an accessible element name (1–140 characters)")
        outcome = await self._execute_point(
            name,
            explicit_target=name,
            consent_via="cli:nus.point",
            purpose="nus_pointer.grounding",
            require_explicit_flag=True,
            allow_local_frame=(params.get("allow_local_frame") is True),
        )
        res = outcome.resolution
        # `ask` guards its reply on the way out; this path must do the same.
        if self.disclosure.leak_in(outcome.reply,
                                   company=self.disclosure.company()) is not None:
            from dataclasses import replace

            outcome = replace(outcome, reply=self.disclosure.deflection(guest=False))
        if not outcome.pointed or res is None:
            out = {"pointed": False, "reply": outcome.reply}
            if outcome.refusal:
                out["refusal"] = outcome.refusal
            return out
        return {
            "pointed": True,
            "reply": outcome.reply,
            "frame_id": res.frame_id,
            "snapshot_id": res.snapshot_id,
            "grounding_source": outcome.grounding_source,
            "label": res.label or "sure",
            "best_guess": outcome.best_guess,
            "unidentified": outcome.unidentified,
        }

    async def _ping(self, params: dict) -> dict:
        return {"pong": True, "version": __version__}

    async def _status(self, params: dict) -> dict:
        runtime = self.config.socket_path.parent
        connectivity = await self._connectivity_snapshot()
        recent = self.store.recent_transcripts(1)
        last = None
        if recent:
            snippet = (recent[0]["cleaned_text"] or recent[0]["raw_text"] or "").strip()
            last = {"snippet": snippet[:80] + ("…" if len(snippet) > 80 else ""),
                    "ts": recent[0]["ts"], "backend": recent[0]["backend"]}
        capture = None
        capture_target = None
        if self._capture_source is not None:
            capture = type(self._capture_source).__name__.replace("Capture", "").lower()
            capture_target = str(getattr(self._capture_source, "target", None)
                                 or "default")
        # BUG 6: the last session's capture facts (node/bytes/peak) and the
        # resolved mic node — "it captured nothing" must be visible here.
        last_capture = None
        try:
            for event in self.store.list_persona_events(kind="capture.stats", limit=1):
                last_capture = json.loads(event.get("detail") or "{}")
                last_capture["ts"] = event.get("ts")
                break
        except Exception as exc:  # BH-K31: a broken diagnostics read must
            # be visible in status, not indistinguishable from "never happened"
            last_capture = {"error": f"{type(exc).__name__}: {exc}"}
        return {
            "running": True,
            "name": self.config.section("persona").get("name", "Tiema"),
            "version": __version__,
            "mode": self.mode,
            "halted": is_halted(runtime),
            "gemini_mode": self.config.gemini_mode,
            "started_at": self.started_at,
            "uptime_s": round(time.monotonic() - self.started_monotonic, 1),
            "outstanding_intents": len(self.store.outstanding_intents()),
            "dictation_active": bool(self._dictation_task and not self._dictation_task.done()),
            "dictation_processing": self._ptt_processing,
            # J5: the last session's measured levels — raw and processed peaks
            # plus the dropout count. Doctor prints these; the limiter is not
            # allowed to be the only witness to what it did.
            "capture_diag": getattr(self, "_last_capture_diag", None),
            "gateway": (self.audio.status() if getattr(self, "audio", None)
                        else None),
            # W7a (2026-10-31): `ptt_session_id` names a LIVE session only
            # — exactly while a holder row exists (the scene-7 evidence:
            # a closed session's id kept being advertised 14 s later with
            # holders empty). History lives in `last_session_id`.
            "ptt_session_id": (self._ptt_session_id
                               if self._ptt_session_id is not None
                               and (self._dictation_task is not None
                                    or self._ptt_session_id in self._ptt_finishing)
                               else None),
            "last_session_id": self._ptt_last_session_id,
            # §4.2: the honest enumeration of mic/Live holders (free tier: 3
            # concurrent Live sessions). The ladder's wake chain reads this.
            "session_holders": self._session_holders(),
            "session_ceiling_s": self._session_ceiling_s(),
            "last_watchdog_close": self._last_watchdog_close,
            "capture": capture,
            "capture_target": capture_target,
            "last_capture": last_capture,
            # SILENCE HOTFIX rule 1: the plain-language line the last voice
            # session left ("she heard nothing"), or None. The durable
            # record is the journal (session.silent_close persona events).
            "last_session_line": self._last_session_line,
            "reply_substitutions": self._reply_substitution_records(limit=5),
            "voice_lock": self._lock_on,
            "hotword": {"armed": self.wake_guard.armed,
                        "state": self.wake_guard.state,
                        "watchdog": self.wake_guard.watchdog.state},
            "last_transcript": last,
            "quota_today_live_calls": self.store.user_turn_calls_since(day_start_iso()),
            "quota_today_housekeeping": self.store.housekeeping_calls_since(day_start_iso()),
            "quota_by_purpose": self.store.calls_by_purpose_since(day_start_iso()),
            "event_subscribers": len(self._subscribers),
            "connectivity": connectivity.as_dict(),
            "connectivity_mode": connectivity.effective_mode,
            "voice": self.speech.status(),
            "class_mode": self.presence.status().as_dict(),
            "knock": self.initiative.status(),
            "showoff": self.showoff.status(),
            "company": self.disclosure.status(),
            "console": {
                "conversation_id": (self.sessions.history()["id"]),
                "messages": len(self.sessions.history()["messages"]),
                "holding": len(self.store.list_holdings("active")),
            },
            "offline_asr": local_asr_status(self.config),
            "cloud_queue": self.store.cloud_job_counts(),
            "phone": self.phone.local_summary(),
        }

    async def _cost(self, params: dict) -> dict:
        month = self.store.llm_summary(month_start_iso())
        today = self.store.llm_summary(day_start_iso())
        today["live_calls"] = self.store.calls_since(day_start_iso())
        # BUG3: quota counts only user turns; housekeeping is reported separately
        today["user_turn_calls"] = self.store.user_turn_calls_since(day_start_iso())
        today["housekeeping_calls"] = self.store.housekeeping_calls_since(day_start_iso())
        today["by_purpose"] = self.store.calls_by_purpose_since(day_start_iso())
        # Keep live_calls as user_turn_calls for quota semantics (the bug was 10 counted as 10 quota)
        today["quota_calls"] = today["user_turn_calls"]
        month["by_purpose"] = month.get("by_purpose", [])
        # BUG6 cost audit: the count alone cannot distinguish the known
        # key/voice errors from a silent Live failure. Every failed row is
        # listed with its purpose and error.
        month["failures_detail"] = self.store.failure_summary_since(month_start_iso())
        # Bug 8: generated replies that never reached the user — the ledger
        # must show the discards too, or a working ledger hides them.
        today["reply_substitutions"] = self._reply_substitution_records(limit=10)
        # BUILD-9S owner surface: today's spend per provider per purpose from
        # the ledger, and the current degradation rung + reason. Ledger reads
        # are local SQLite; the ladder reads the same caps/buckets that gate
        # dispatch, so the CLI can never disagree with enforcement.
        from .cost import provider_cost_report

        providers = provider_cost_report(self.store, day_start_iso())
        try:
            ladder = self.provider_router.ladder_state()
        except Exception as exc:  # an unreadable state file must not kill `cost`
            ladder = {"level": "?", "reason": f"ladder unreadable: {type(exc).__name__}",
                      "gemini_flash": False, "gemini_flash_lite": False,
                      "material_diverted": False, "caps": {}, "buckets": {}}
        return {"month": month, "today": today,
                "quota": self.config.section("quota"),
                "tier": self.config.section("privacy").get("tier", "free"),
                "providers": providers, "ladder": ladder}

    async def _ack(self, params: dict) -> dict:
        """§18: acknowledge first, think second. Pure local code — this
        handler cannot reach GeminiClient by construction. Speech is a
        cache lookup only here; synthesis happens at startup/warm time."""
        ack = self.governor.ack()
        kind = str(params.get("kind") or "on_it")
        cue = kind == SESSION_CUE_KIND
        route = self.speech.route("" if cue else STANDARD_ACKS.get(kind, "On it."))
        cached = self.speech.cached_ack(kind)
        class_mode = self.presence.status().enabled
        should_speak = bool(params.get("speak",
                                      self.config.section("tts").get("speak_acks", True)))
        # Scene-3b reporting fix: whenever nothing is going to play, the ack
        # says WHY (the owner's evidence read played:false with no explanation
        # on a stop ack that is silent by design).
        suppressed = None
        if class_mode:
            should_speak = False       # spoken acks OFF in class mode
            suppressed = "class mode: spoken acks OFF"
        elif not should_speak:
            suppressed = ("speak=False requested (release ack — never "
                          "spoken by design)" if params.get("speak") is False
                          else "speak_acks off in [tts]")
        if should_speak and cached is None and not route["muted"]:
            await self._await_ack_cache()          # VB-13: boot warming, once
            cached = self.speech.cached_ack(kind)
        ack["speech"] = {**route, "ack_kind": kind, "cue": cue,
                         "audio_path": cached,
                         "cached": cached is not None, "played": False,
                         # A miss while she is supposed to speak is a reported
                         # condition (VB-2), not a verdict: the re-warm below is
                         # what makes the next press audible.
                         "cache_miss": cached is None and not route["muted"],
                         "class_mode": class_mode,
                         "speak_suppressed": suppressed}
        if cached is None:
            self._schedule_rewarm_if_requested()   # VB-2: miss -> one warm cycle
        if should_speak and cached:
            self._queue_ack_playback(kind)
            ack["speech"]["queued"] = True
        self.store.log_persona_event(iso_now(), "ack", json.dumps(ack))
        return ack

    # Intents that change the user's files. Reached from a dictation transcript,
    # they get the strict gate; read-only intents keep their normal behaviour.
    MUTATING_INTENTS = ("undo",)

    def _command_gate(self, result: dict) -> dict | None:
        """VB-8: no intent executes from a transcript she is not sure about.

        Command mode and dictation share one microphone, so background speech (a
        TV saying "undo.") lands in the same buffer as a deliberate command and the
        same buffer used to feed the intent ladder directly. Two facts decide it,
        both already computed: cleanup's `flagged` (the transcript is unreliable and
        kept for review) and ASR's `confidence`. A veto is silent about actions and
        loud about state: the text, the numbers, and the fact that nothing ran.
        """
        from .intents import route as route_intent

        text = str(result.get("text") or "").strip()
        confidence = result.get("confidence")
        flagged = bool(result.get("flagged"))
        threshold = float(self.config.section("transcribe").get("command_min_confidence",
                                                                 0.85))
        try:
            intent = route_intent(text)
        except Exception:            # a router that cannot parse cannot act either
            intent = None
        mutating = bool(intent is not None and str(getattr(intent, "kind", ""))
                        in self.MUTATING_INTENTS)
        low = confidence is not None and float(confidence) < threshold
        unknown = confidence is None
        # Flagged or below-threshold: nothing is routed, because the words
        # themselves are in doubt. Known-confident, or unknown-but-harmless
        # (a read-only intent): the ladder runs, as it did before. `mutating`
        # is the line a mumble can never cross on an unverifiable transcript.
        if not (flagged or low or (unknown and mutating)):
            return None
        reasons = []
        if flagged:
            reasons.append("cleanup flagged this transcript as unreliable")
        if low:
            reasons.append(f"ASR confidence {float(confidence):.2f} is below "
                           f"{threshold:.2f}")
        if unknown and mutating:
            reasons.append("confidence is unknown and the intent would change files")
        # §4.8: a rejected transcription is a visible marker line — the text
        # is kept (it is in the journal), nothing ran, and the reason is plain.
        log_event("transcription.rejected", level="warn",
                  session_id=str(result.get("session_id") or ""),
                  verdict="rejected",
                  detail=((f"model_version={result['model']}; "
                           if result.get("model") else "")
                          + "nothing executed — " + "; ".join(reasons)
                          + f"; transcript kept: {text[:60]!r}"))
        return {
            "via": "refused",
            "executed": False,
            "intent": (getattr(intent, "kind", None) if intent is not None else None),
            "text": text,
            "confidence": confidence,
            "flagged": flagged,
            "threshold": threshold,
            "reason": "; ".join(reasons) or "gated",
            "note": ("Not executed — " + "; ".join(reasons)
                      + ". Repeat it clearly, or run the command deliberately "
                        "(`assist undo`, `assist remember ...`)."),
        }

    async def _halt(self, params: dict) -> dict:
        set_halt(self.config.socket_path.parent)
        self.mode = "halted"
        # G.7.3(i)/M-4 interrupt: drain any streamed playback queue + flag
        # (cutoff < 100 ms contract) and reset the turn state — halt must
        # stop mid-reply, not just stop the executor (G.7.2's gap).
        try:
            cutoff = await asyncio.to_thread(self.speech.interrupt_speech)
        except Exception as exc:  # halt never fails on speech
            cutoff = {"interrupted": False,
                      "error": f"{type(exc).__name__}: {exc}"[:120]}
        self._set_speaking(False)
        await self.broadcast({"event": "status.changed", "mode": self.mode, "halted": True})
        return {"halted": True, "note": "executor checks this flag between every op (§4.4)",
                "speech_interrupted": cutoff}

    async def _resume(self, params: dict) -> dict:
        clear_halt(self.config.socket_path.parent)
        if self.mode == "halted":
            self.mode = "idle"
        await self.broadcast({"event": "status.changed", "mode": self.mode, "halted": False})
        return {"halted": False}

    async def _mode_status(self, params: dict) -> dict:
        status = await self._connectivity_snapshot(
            refresh=bool(params.get("refresh", True)))
        return {"connectivity": status.as_dict(),
                "cloud_queue": self.store.cloud_job_counts(),
                "session_active": self._session_active()}

    async def _mode_set(self, params: dict) -> dict:
        value = str(params.get("mode") or params.get("preference") or "")
        if not value:
            raise ValueError("mode.set needs params.mode = auto|online|offline")
        status = await asyncio.to_thread(
            self.mode_manager.request_preference,
            value, active_session=self._session_active())
        await self._note_connectivity_transition(status)
        await self.broadcast({"event": "status.changed", "mode": self.mode,
                              "connectivity": status.as_dict()})
        return {"connectivity": status.as_dict(),
                "session_active": self._session_active(),
                "note": ("switch parked until the active session finishes"
                         if status.switch_parked else "mode applied")}

    async def _mode_refresh(self, params: dict) -> dict:
        status = await asyncio.to_thread(self.mode_manager.refresh, force=True)
        await self._note_connectivity_transition(status)
        return {"connectivity": status.as_dict()}

    async def _console_state(self, params: dict) -> dict:
        snapshot = self.console.snapshot()
        # SILENCE HOTFIX rule 1: the console's status line — her own plain
        # words about the last voice session ("she heard nothing"), so the
        # next time the console is open the silence is explained. The data
        # surface carries it; rendering it prettily is the console-home
        # round's business, not this hotfix's.
        snapshot["status_line"] = self._last_session_line
        return snapshot

    async def _console_say(self, params: dict) -> dict:
        """A text turn in the SAME conversation a voice turn writes to."""
        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("console.say needs params.text")
        result = await self._ask({
            "text": text, "speak": bool(params.get("speak", False)),
            "channel": "console",
        })
        return {**result, "channel": "console",
                "conversation": self.sessions.history(limit=int(
                    params.get("history_limit", 40)))}

    async def _console_command(self, params: dict) -> dict:
        """Owner-gated console draft decision command (console/CONSUMER-CONTRACT.md)."""
        self._require_ipc_owner()
        command = str(params.get("command") or "").strip()
        draft_id = str(params.get("draft_id") or "").strip()
        if command not in ("draft.approve", "draft.reject"):
            raise ValueError(
                "console.command requires command in ('draft.approve', 'draft.reject')"
            )
        if not draft_id:
            raise ValueError("console.command requires a non-empty draft_id")
        if command == "draft.approve":
            result = await self._phone_approve({"draft_id": draft_id})
            return {"accepted": True, "command": command, **result}
        result = await self._phone_reject({"draft_id": draft_id})
        return {"accepted": True, "command": command, **result}

    # -- the console's screens (board.py) ------------------------------------
    _focus: dict | None = None

    async def _console_board(self, params: dict) -> dict:
        """People, reminders, lists, jobs and facts, for the console to draw."""
        self._require_ipc_owner()
        view, person = str(params.get("view") or "chat"), str(params.get("person") or "")
        if view not in board.VIEWS or not re.fullmatch(r"[0-9a-f]{0,16}", person):
            raise ValueError("console.board: unknown view or person")
        phone, insta = self._phone, self._insta
        now = {"mic": self.wake_guard.state if self.wake_guard.armed else "off", "lock": self._lock_on,
               "whatsapp": phone is not None, "instagram": insta is not None and insta.graph is not None}
        return await asyncio.to_thread(
            board.build, owner=self.desk._owner().split()[0], company=self.disclosure.company(), now=now, settings=self._settings_now(), focus=self._focus,
            reminded=self.store.past_reminders,
            reception=self._front_desk, reminders=self.store.reminders(), lists=self._lists()._all(), jobs=list(self.helper.jobs.values()),
            folder=self.helper.folder, facts=self.store.list_facts, chat=self.store.recent_messages, view=view, person=person)

    #: What the settings tab keeps, and what each may be. The config file is only the starting point.
    _KEPT = {"voice_pitch": float, "voice_pace": float, "candour": float,                      # noqa: RUF012
             "verbosity": ("quiet", "normal", "chatty")}

    def _settings_now(self) -> dict:
        pitch, pace = self.speech.shade
        return {"voice_pitch": pitch, "voice_pace": pace, "candour": self.governor.candour, "verbosity": self.governor.verbosity,
                "wake": "on" if self._hotword_wanted or self.wake_guard.armed else "off",
                "quiet": "on" if self.presence.status().enabled else "off", "company": "on" if self.disclosure.company() else "off"}

    def _use_setting(self, key: str, value) -> None:
        if key in ("voice_pitch", "voice_pace"):
            pitch, pace = self.speech.shade
            self.speech.shade = tidy(value, pace) if key == "voice_pitch" else tidy(pitch, value)
        elif key == "candour":
            self.governor.candour = min(1.0, max(0.0, float(value)))
        elif key == "verbosity":
            self.governor.verbosity = value

    def _kept_settings(self) -> dict:
        try:
            kept = json.loads(self.store.get_state("console_settings") or "{}")
        except ValueError:
            return {}
        return kept if isinstance(kept, dict) else {}

    def _restore_settings(self) -> None:
        for key, value in self._kept_settings().items():
            with contextlib.suppress(ValueError, TypeError):
                if key in self._KEPT:
                    self._use_setting(key, value)
        if self._kept_settings().get("wake") == "off":      # he switched her ears off; a restart isn't him changing his mind
            self._hotword_wanted = False

    def _keep_setting(self, key: str, value) -> None:
        self.store.set_state("console_settings", json.dumps({**self._kept_settings(), key: value}))

    async def _console_set(self, key: str, value: str) -> dict:
        """One setting, from the owner's own click. The voice lock isn't here: that stays on F2."""
        allowed = self._KEPT.get(key, ("on", "off") if key in ("wake", "quiet", "company") else None)
        if allowed is None or (allowed is not float and value not in allowed):
            raise ValueError("console.act: unknown setting")
        if key == "wake":
            try:
                await (self._hotword_start if value == "on" else self._hotword_stop)({})
            except ValueError as exc:
                return {"done": False, "say": f"I couldn't start listening: {exc}"[:200]}
            self._hotword_wanted = value == "on"
            self._keep_setting("wake", value)
        elif key == "quiet":
            await self._class_set({"enabled": value == "on"})
        elif key == "company":
            await self._privacy_set({"company": value == "on"})
        else:
            self._use_setting(key, float(value) if allowed is float else value)
            self._keep_setting(key, self._settings_now()[key])
        return {"done": True, "say": ""}

    def _lists(self):
        from .handy import Lists

        return Lists(self.config.data_dir / "lists.json")

    async def _console_act(self, params: dict) -> dict:
        """One button on the console. Each is the owner's own click, and does exactly what it says."""
        self._require_ipc_owner()
        do, wanted = str(params.get("do") or ""), str(params.get("id") or "")
        words = " ".join(str(params.get("text") or "").split())[:1000]
        if do == "set":
            return await self._console_set(wanted, words)
        if do == "hear":
            self._track_task(asyncio.create_task(asyncio.to_thread(self.speech.speak, "This is how I sound now. Better, or did you break me?")))
            return {"done": True, "say": ""}
        if self.disclosure.company():
            return {"done": False, "say": "Not while someone is with you."}
        if do in ("tell", "settle", "name"):
            who = next((k for k in (self._front_desk.people if self._front_desk else ()) if board.tag(k) == wanted), None)
            if who is None:
                return {"done": False, "say": "I can't find that person any more."}
            if do == "name":
                if not re.search(r"[^\W\d_]", words):
                    return {"done": False, "say": "Give them a name first."}
                return {"done": True, "say": f"Saved as {self._front_desk.rename(who, words)}."}
            if do == "settle":
                self._front_desk.settle(who)
                return {"done": True, "say": "Cleared. I didn't text them."}
            line = self._insta if who.startswith("ig:") else self._phone
            if not words or line is None:
                return {"done": False, "say": "Write your answer first." if not words else "That line isn't connected right now."}
            before = len(self._front_desk.people[who]["turns"]), self._front_desk.people[who]["at"]
            said = await asyncio.to_thread(line.tell, who, words)
            person = self._front_desk.people.get(who, {"turns": [], "at": 0})
            return {"done": (len(person["turns"]), person["at"]) != before and not person.get("asks"), "say": said}
        if do == "drop_reminder" and wanted.isdigit():
            there = any(r["id"] == int(wanted) for r in self.store.reminders())
            self.store.close_reminders([int(wanted)], "cancelled")
            return {"done": there, "say": "Reminder cancelled." if there else "That reminder is already gone."}
        if do in ("tick", "add") and wanted and words:
            return {"done": True, "say": getattr(self._lists(), "off" if do == "tick" else "add")(wanted, [words])}
        if do == "forget" and wanted.isdigit():
            gone = self.store.forget_facts(wanted)
            return {"done": bool(gone), "say": "Forgotten." if gone else "I'd already forgotten that."}
        if do == "stop_job" and wanted.isdigit():
            job = self.helper.jobs.get(int(wanted))
            if job is None:
                return {"done": False, "say": "That job is already finished."}
            job.stopped = True
            if job.task is not None:
                job.task.cancel()
            return {"done": True, "say": "Stopped."}
        if do == "open_job":
            path = await asyncio.to_thread(board.folder_of, self.helper.folder, wanted)
            if path is None:
                return {"done": False, "say": "That folder is gone."}
            trouble = await asyncio.to_thread(lambda: self.desk.desktop.launch([self.desk.desktop.folder_opener(), str(path)]))
            return {"done": trouble in ("", "quiet"), "say": "Opened." if trouble in ("", "quiet") else "I couldn't open that folder."}
        raise ValueError("console.act: unknown action")

    async def _guest_wrote(self, urgent: bool) -> None:
        """The notice that someone wrote. Clicking it opens the console where they are."""
        from .initiative import notify_guest

        if await asyncio.to_thread(notify_guest, urgent):
            self._focus = {"view": "messages", "at": time.time()}
            opener = Path.home() / ".config" / "hypr" / "elaria-console-launch.sh"
            if opener.is_file():
                await asyncio.to_thread(self.desk.desktop.launch, ["sh", str(opener)])

    # -- on-demand phone lane (IF-1 / IF-2 / IF-3 / IF-6, owner-gated) -------
    async def _flush_phone_events(self) -> None:
        for frame in self.phone.drain_events():
            await self.broadcast(frame)

    async def _replay_console_drafts(self, writer) -> None:
        """Replay retained IF-2 draft frames to a console subscriber."""
        frames = await asyncio.to_thread(self.phone.console_replay_frames)
        for frame in frames:
            if writer not in self._subscribers:
                return
            try:
                writer.write((json.dumps(frame) + "\n").encode())
                await asyncio.wait_for(writer.drain(), timeout=1.0)
            except (ConnectionResetError, BrokenPipeError, RuntimeError, OSError):
                self._subscribers.discard(writer)
                return
            except TimeoutError:
                return

    async def _phone_status(self, params: dict) -> dict:
        self._require_ipc_owner()
        try:
            return await asyncio.to_thread(self.phone.status)
        finally:
            await self._flush_phone_events()

    async def _phone_inbox(self, params: dict) -> dict:
        self._require_ipc_owner()
        thread_id = params.get("thread_id")
        limit = params.get("limit")
        if limit is not None:
            limit = _int_param(params, "limit", minimum=1)
        try:
            result = await asyncio.to_thread(
                self.phone.inbox,
                thread_id=thread_id,
                limit=limit,
            )
            if bool(params.get("draft")) and result.get("ok"):
                chosen_thread = thread_id
                chosen_recipient = None
                chosen_body = None
                if chosen_thread is not None and result.get("messages"):
                    inbound = [
                        m for m in result["messages"]
                        if not m.get("outgoing") and str(m.get("body") or "").strip()
                    ]
                    if inbound:
                        latest = inbound[-1]
                        chosen_body = str(latest.get("body") or "")
                        chosen_recipient = str(latest.get("sender") or "")
                elif result.get("conversations"):
                    first_conv = result["conversations"][0]
                    chosen_thread = first_conv.get("threadId")
                    addresses = first_conv.get("addresses") or []
                    chosen_recipient = str(addresses[0]) if addresses else ""
                    chosen_body = str(first_conv.get("snippet") or "")
                if chosen_thread and chosen_recipient and chosen_body is not None:
                    connectivity = await self._connectivity_snapshot()
                    draft_res = await asyncio.to_thread(
                        self.phone.draft_reply,
                        thread_id=chosen_thread,
                        recipient=chosen_recipient,
                        inbound_body=chosen_body,
                        is_offline=connectivity.is_offline,
                    )
                    result["draft"] = draft_res["draft"]
                    result["draft_id"] = draft_res["draft_id"]
                    result["suspected_injection"] = draft_res["suspected_injection"]
            return result
        finally:
            await self._flush_phone_events()

    async def _phone_notifications(self, params: dict) -> dict:
        """On-demand notification read enforcing the 2026-11-27 privacy ruling."""
        self._require_ipc_owner()
        for forged in ("voiceprint_score", "voice_verified", "owner_verified"):
            if forged in params:
                raise ValueError(
                    f"refused: phone.notifications does not accept caller-supplied {forged!r}; "
                    "owner authority comes from kernel IPC/daemon verification only"
                )
        reveal = bool(params.get("reveal", False))
        speaker = str(params.get("speaker") or "owner").strip().lower()
        restricted = bool(
            self.showoff.status().get("active")
            or self.disclosure.company()
            or speaker != "owner"
        )
        # Voice-initiated reveal fails closed unless backed by a live verified voice session.
        voice_verified: bool | None = None
        if bool(params.get("from_voice")):
            voice_verified = False
        try:
            return await asyncio.to_thread(
                self.phone.notifications,
                reveal_body=reveal,
                restricted=restricted,
                owner_verified=True,
                voice_verified=voice_verified,
            )
        finally:
            await self._flush_phone_events()

    async def _phone_draft(self, params: dict) -> dict:
        self._require_ipc_owner()
        connectivity = await self._connectivity_snapshot()
        try:
            return await asyncio.to_thread(
                self.phone.draft_reply,
                thread_id=params.get("thread_id"),
                conversation_id=params.get("conversation_id"),
                recipient=params.get("recipient"),
                inbound_body=params.get("inbound_body"),
                is_offline=connectivity.is_offline,
                source=str(params.get("source") or "sms"),
            )
        finally:
            await self._flush_phone_events()

    async def _phone_drafts(self, params: dict) -> dict:
        self._require_ipc_owner()
        state = params.get("state", "pending")
        try:
            return await asyncio.to_thread(self.phone.list_drafts, state=state)
        finally:
            await self._flush_phone_events()

    async def _phone_approve(self, params: dict) -> dict:
        self._require_ipc_owner()
        draft_id = str(params.get("draft_id") or "").strip()
        body = params.get("body")
        device = params.get("device")
        halted = is_halted(self.config.socket_path.parent)
        try:
            return await asyncio.to_thread(
                self.phone.approve_draft,
                draft_id,
                body=str(body) if body is not None else None,
                device=str(device) if device is not None else None,
                halted=halted,
            )
        finally:
            await self._flush_phone_events()

    async def _phone_reject(self, params: dict) -> dict:
        self._require_ipc_owner()
        draft_id = str(params.get("draft_id") or "").strip()
        reason = params.get("reason")
        try:
            return await asyncio.to_thread(
                self.phone.reject_draft,
                draft_id,
                reason=str(reason) if reason is not None else None,
            )
        finally:
            await self._flush_phone_events()

    async def _phone_revoke(self, params: dict) -> dict:
        self._require_ipc_owner()
        device_id = params.get("device_id")
        try:
            return await asyncio.to_thread(
                self.phone.revoke_device,
                device_id=str(device_id) if device_id is not None else None,
            )
        finally:
            await self._flush_phone_events()

    # -- the knock (§19.2 as amended) ----------------------------------------
    def _knock_dict(self, knock: dict) -> dict:
        return {**knock, "silent": self.presence.status().enabled,
                "first_line": knock.get("reason")}

    async def _knock_list(self, params: dict) -> dict:
        status = params.get("status", "pending")
        limit = int(params.get("limit", 50))
        knocks = ([self._knock_dict(k)
                   for k in self.store.list_knocks(status, limit=limit)]
                  if status else
                  [self._knock_dict(k)
                   for k in self.store.list_knocks(None, limit=limit)])
        return {"knocks": knocks, "status": self.initiative.status(),
                "class_mode": self.presence.status().as_dict()}

    async def _knock_raise(self, params: dict) -> dict:
        try:
            knock = self.initiative.raise_knock(
                topic=str(params.get("topic") or ""),
                reason=str(params.get("reason") or ""),
                kind=str(params.get("kind") or "follow-up"),
                urgency=str(params.get("urgency") or "normal"),
                referent=params.get("referent"),
                commitment_id=(_int_param(params, "commitment_id")
                               if params.get("commitment_id") is not None
                               else None))
        except InitiativeError as exc:
            raise ValueError(str(exc)) from exc
        # BH-K9: delivering the knock runs subprocesses (desktop
        # notification + player, up to 5s each) — on this event loop it
        # froze every IPC call, ptt.stop included, and the knock played
        # outside the speaking gate into any open capture. Thread + gate;
        # class mode is a silent pulse (BH-H13: emit stays in-handler).
        knock_emit = self.knock_signal.emit
        if self.presence.status().enabled:
            signal = knock_emit(knock, class_mode=True)
        else:
            self._set_speaking(True)
            try:
                signal = await asyncio.to_thread(
                    knock_emit, knock, class_mode=False)
            finally:
                self._set_speaking(False)
        knock = self._knock_dict(knock)
        await self.broadcast({"event": "knock.raised", "knock": knock,
                              "signal": signal})
        return {"knock": knock, "signal": signal}

    async def _knock_accept(self, params: dict) -> dict:
        # The request method plus the kernel-authenticated socket peer is the
        # owner's explicit accept. Serialized channel/score claims are not
        # authority, on either the wake-knock or initiative path (I5).
        if "channel" in params or "voiceprint_score" in params:
            raise ValueError(
                "refused: knock.accept does not accept caller-supplied "
                "channel or voiceprint_score; use the authenticated owner action")
        knock_id = _int_param(params, "id")
        knock_row = self.store.get_knock(knock_id)
        if knock_row is not None and knock_row.get("kind") == "wake":
            return await self._wake_knock_accept(knock_id, params)
        class_now = self.presence.status().enabled
        speech_status = self.speech.status()
        voice_muted = bool(
            speech_status.get("muted")
            if "muted" in speech_status
            else (speech_status.get("voice") or {}).get("muted")
        )
        try:
            result = self.initiative.accept(
                knock_id, class_mode=class_now,
                voice_available=not voice_muted)
        except InitiativeError as exc:
            existing = self.store.get_knock(knock_id)
            existing_msgs = self.sessions.history(limit=40).get("messages") or []
            already_appended = any(
                m.get("via") == "knock" and m.get("text") == (existing or {}).get("reason")
                for m in existing_msgs
            )
            if existing and existing.get("status") == "accepted" and not already_appended:
                mode = "console" if class_now or voice_muted else "voice"
                result = {
                    "knock": existing,
                    "open": mode,
                    "first_line": existing["reason"],
                    "class_mode": class_now,
                }
            else:
                raise ValueError(str(exc)) from exc
        opened = result["open"]
        # Her REASON is the first line of the turn, whichever surface opened.
        first_row: dict = {}
        first_row_absent = None
        if self.initiative.sessions is None:
            first_row = self.sessions.append(
                "assistant", result["first_line"],
                channel=opened, via="knock", ts=iso_now()) or {}
        else:
            # The initiative path already wrote her first line; its id is not
            # captured here, and sampling history after the fact would not be
            # causal — so this is a declared absence, not an invented id.
            first_row_absent = ("appended by the initiative path; its id is "
                                "not captured here")
        conversation_id = self.sessions.history()["id"]
        payload = {**result, "conversation_id": conversation_id,
                   "message_id": first_row.get("message_id"),
                   "message_id_absent": first_row_absent,
                   "conversation": self.sessions.history(
                       limit=int(params.get("history_limit", 40)))}
        await self.broadcast({"event": "knock.accepted",
                              "knock": result["knock"],
                              "open": opened, "first_line": result["first_line"],
                              "conversation_id": conversation_id})
        await self.broadcast({"event": "conversation.message",
                              "conversation_id": conversation_id,
                              "message_id": first_row.get("message_id"),
                              "channel": opened, "role": "assistant"})
        return payload

    async def _wake_knock_accept(self, knock_id: int, params: dict) -> dict:
        """Accept a wake-knock only for the authenticated local IPC owner (I5).

        Voice accept is unavailable until fresh accept audio is captured and
        scored inside the daemon; the request body cannot choose a channel or
        supply a confidence score. The guest door stays show-off's alone.
        """
        from .wake_guard import WakeGuardError

        principal = self._require_ipc_owner()
        try:
            gate = self.wake_guard.wake_knock_accepted(
                knock_id=knock_id, principal=principal)
        except WakeGuardError as exc:
            raise ValueError(str(exc)) from exc
        class_now = self.presence.status().enabled
        result = self.initiative.accept(
            knock_id, class_mode=class_now,
            voice_available=(gate.get("open") == "listening"))
        opened = gate.get("open", result.get("open"))
        payload = {**result, "open": opened, "wake": gate}
        await self.broadcast({"event": "knock.accepted",
                              "knock": result["knock"],
                              "open": opened, "first_line": result["first_line"]})
        return payload

    async def _knock_decline(self, params: dict) -> dict:
        knock_id = _int_param(params, "id")
        try:
            result = self.initiative.decline(knock_id)
        except InitiativeError as exc:
            raise ValueError(str(exc)) from exc
        self._wake_knock_denied(knock_id, "declined")
        await self.broadcast({"event": "knock.changed", "knock": result["knock"],
                              "action": "declined"})
        return result

    def _wake_knock_denied(self, knock_id: int, action: str) -> None:
        """Decline/ignore of a wake-knock returns the gate to sleep."""
        row = self.store.get_knock(knock_id)
        if (row is not None and row.get("kind") == "wake"
                and self.wake_guard.state == "wake_knock"):
            self.wake_guard.wake_knock_denied(knock_id=knock_id, action=action)

    async def _knock_later(self, params: dict) -> dict:
        try:
            result = self.initiative.later(
                _int_param(params, "id"), hours=params.get("hours"))
        except InitiativeError as exc:
            raise ValueError(str(exc)) from exc
        await self.broadcast({"event": "knock.changed", "knock": result["knock"],
                              "action": "snoozed"})
        return result

    async def _knock_ignore(self, params: dict) -> dict:
        knock_id = _int_param(params, "id")
        try:
            result = self.initiative.ignore(knock_id)
        except InitiativeError as exc:
            raise ValueError(str(exc)) from exc
        self._wake_knock_denied(knock_id, "ignored")
        await self.broadcast({"event": "knock.changed", "knock": result["knock"],
                              "action": "retired" if result["retired"] else "ignored"})
        return result

    async def _read_for(self, text: str, *, offline: bool
                        ) -> tuple[str, str, str | None] | None:
        """Read one named file and answer from it: plain code, then one model call."""
        found = await asyncio.to_thread(self.desk.file_question, text)
        if found is None:
            return None
        from .desk import file_prompt, readable_text

        never = list(self.config.section("privacy").get("never_send_to_cloud") or [])
        content, problem = await asyncio.to_thread(readable_text, found, never)
        if problem:
            return problem, DESK_VIA, None
        if offline:
            return (f"I found {found['name']}, but I'm offline and need Gemini to read it.",
                    DESK_VIA, None)
        try:
            result = await self._generate(
                file_prompt(text, found["name"], content),
                purpose="user_turn", is_user_turn=True)
        except TimeoutError:
            return f"I found {found['name']}, but Gemini didn't answer in time.", DESK_VIA, None
        answer = str(result.text or "").strip()
        if not answer:
            return f"I found {found['name']}, but got no answer about it.", DESK_VIA, None
        return f"{answer}\n(From {found['name']}.)", "gemini-file", result.model

    async def _drive_for(self, text: str, *, offline: bool
                         ) -> tuple[str, str, str | None] | None:
        """Do a job inside one named window: look, plan, act, look again."""
        found = await asyncio.to_thread(self.desk.screen_goal, text)
        if found is None:
            return None
        from . import screen as hands

        window, goal = found
        name = self.desk.screen.title(window)
        if hands.PRIVATE.search(f"{window.get('class', '')} {window.get('title', '')}"):
            return (f"I don't send what's in {name} to Gemini, so I can't plan a job there. "
                    "Tell me one step at a time, like \"click Search\".", DESK_VIA, None)
        if offline:
            return ("I need Gemini to plan that and I'm offline. One step at a time still works.",
                    DESK_VIA, None)
        never = list(self.config.section("privacy").get("never_send_to_cloud") or [])
        done, stops, model = [], self.desk.stops, None
        for _ in range(4):
            try:
                controls = await asyncio.to_thread(self.desk.screen_controls, window, never)
                result = await self._generate(
                    hands.plan_prompt(goal, name, controls, done),
                    purpose="user_turn", is_user_turn=True)
            except hands.Refused as exc:
                return " ".join([*done[-1:], str(exc)]), DESK_VIA, model
            except TimeoutError:
                return (f"Gemini didn't answer in time. I got this far: "
                        f"{' '.join(done) or 'nothing yet.'}", DESK_VIA, model)
            model = result.model
            plan = hands.read_plan(str(result.text or ""), len(controls))
            if self.desk.stops != stops:
                return f"Stopped. So far: {' '.join(done) or 'nothing.'}", DESK_VIA, model
            if plan is None:
                return (f"I couldn't work out safe steps for that in {name}. So far: "
                        f"{' '.join(done) or 'nothing changed.'}", DESK_VIA, model)
            if not plan["steps"]:
                # Its words are a claim; the boxes are what was actually read.
                holds = [c["holds"] for c in controls if c.get("holds")]
                shown = f" {name} shows: {holds[0][:120]}" if len(holds) == 1 else ""
                if plan["done"] and done:
                    return f"I did those steps in {name}.{shown or ' ' + plan['say']}".strip(), "gemini-screen", model
                return plan["say"] or f"I can't do that in {name}.", "gemini-screen", model
            made = await asyncio.to_thread(self.desk.screen_steps, window, controls, plan["steps"])
            done.append(made.text)
            if not made.ok or made.asked:
                return made.text, DESK_VIA, model
            if plan["done"]:
                # Reading the result is plain code; no second model call for it.
                try:
                    after = await asyncio.to_thread(self.desk.screen_controls, window, never)
                except hands.Refused:
                    after = []
                holds = [c["holds"] for c in after if c.get("holds")]
                return (f"I did those steps in {name}. It shows: {holds[0][:120]}" if len(holds) == 1 else
                        f"I did those steps in {name}. The last: {made.text}"[:300]), "gemini-screen", model
        return (f"I stopped after four rounds in {name} without being sure it's finished. "
                "Have a look.", DESK_VIA, model)

    async def _show_for(self, text: str) -> tuple[str, str, str | None] | None:
        """"Circle the word blueprint", "where's the settings button": the ring.

        A control's own name is asked of the accessibility bus; anything else is
        read off the screen here. No model is involved."""
        from .nus_pointer import parse_point_instruction

        words = sight.parse(text)
        if words is None and self._looked_for and sight.AGAIN.match(text) \
                and time.monotonic() - self._looked_for[0] < 180:
            words = self._looked_for[1]
        control = None if words else parse_point_instruction(text)
        if words is None and control is None:
            return None
        if (self.config.section("nus_pointer").get("enabled") is not True
                or is_halted(self.config.socket_path.parent)
                or self.showoff.status().get("active")):
            return "Pointing at the screen is switched off right now.", DESK_VIA, None
        if control is not None:
            outcome = await self._execute_point(text, consent_via="ask")
            if outcome.pointed:
                return outcome.reply, DESK_VIA, None
            if not (control.role_hint or re.search(
                    r"\bscreen\b|\b(?:circle|highlight|point)\b", text, re.IGNORECASE)):
                return None             # "where can I find cheap flights" is a question
            words = control.target_name
        try:
            self._looked_for = (time.monotonic(), words)
            found, reply = await asyncio.to_thread(
                sight.circle, words, self._eye, self._nus_surface)
            log_event("sight.looked", verdict="found" if found else "missed")
        except Exception as exc:
            log_event("sight.failed", level="warn", detail=type(exc).__name__)
            reply = "I tried to look at your screen and couldn't. Nothing was circled."
        return reply, DESK_VIA, None

    def _first_asked(self, text: str) -> str | None:
        """"What was the first thing I asked you today?" is a look at the history, not a guess."""
        asked, text = text.strip(), re.sub(r"^\W*(?:(?:tiema|elaria)\W+)?what\s+did\s+i\s+(?:just|last)\s+(ask|say|tell)(?:\s+(?:to\s+)?you)?\W*$", "what was the last thing i said", text, flags=re.IGNORECASE)
        m = re.fullmatch(r"\W*(?:(?:tiema|elaria)\W+)?what\s+(?:was|is)\s+the\s+(first|last)\s+(?:thing|question)\s+(?:that\s+)?i\s+(?:asked|said|told)(?:\s+(?:to\s+)?you)?(?:\s+(today))?\W*", text, re.IGNORECASE)
        if m is None or self.disclosure.company():
            return None
        today = datetime.now().astimezone().date()
        said = [r["text"] for r in self.store.recent_messages(600) if r["role"] == "user" and r["text"].strip() != asked
                and datetime.fromisoformat(str(r["ts"]).replace("Z", "+00:00")).astimezone().date() == today]
        if not said:
            return "That's the first thing you've said to me today."
        return f'It was: "{(said[0] if m[1].lower() == "first" else said[-1])[:200]}"'

    async def _private_for(self, text: str) -> str | None:
        """What they once wrote about something private: shown here, given to no model.
        The reply, which is spoken by a cloud voice and kept as history, holds none of it."""
        if not self.knows.looks_back(text):
            return None
        if self.disclosure.company():
            return "Ask me that when we're alone."
        if self._phone_turn.get():      # it opens on a screen they may not be near
            return "What you once wrote stays on the laptop. Ask me there."
        found = await asyncio.to_thread(self.knows.private_answer, text)
        if found is None:
            return None
        count, page = found
        problem = await asyncio.to_thread(self.desk.desktop.launch,
                                          ["kwrite" if shutil.which("kwrite") else "xdg-open", str(page)])
        many = "one thing" if count == 1 else f"{count} things"
        return (f"I found {many} you wrote about that. It's private, so it's on your screen and I haven't sent it anywhere."
                if problem in ("", None, "quiet") else f"I found {many} you wrote about that, but I couldn't open the window.")

    async def _job_for(self, text: str, recent: list[dict], *, offline: bool
                       ) -> tuple[str, str, str | None] | None:
        """Work that takes a while goes to the background; so do questions about it."""
        waiting = self._job_question
        if waiting is not None and not waiting.done() and (answer := helper.YES_OR_NO.match(text)):
            waiting.set_result(bool(answer["yes"]))
            return ("Okay, going ahead." if answer["yes"] else "Okay, I won't."), DESK_VIA, None
        if helper.STOP.match(text) and not self.helper.jobs:
            return "No job is running.", DESK_VIA, None
        if self.helper.jobs and (helper.STOP.match(text) or helper.JUST_STOP.match(text)):
            count = await self.helper.stop()
            return ("Stopped it." if count == 1 else f"Stopped {count} jobs."), DESK_VIA, None
        if helper.HOW_GOES.match(text) and self.helper.jobs:
            return self.helper.progress(), DESK_VIA, None
        if self.helper.coach is not None and helper.UNHAPPY.match(text):
            await asyncio.to_thread(self.helper.coach.complaint, text)
        if self.builder is not None and (built := await self._build_for(text, offline=offline)) is not None:
            return built, DESK_VIA, None
        if (self.helper.browser is not None and not offline and not self.helper.browser.lock.locked()
                and (what := tube.wanted(text)) is not None and not self.showoff.status().get("active")):
            try:
                name = await tube.play(self.helper.browser, what)
            except browser.Refused as why:
                log_event("tube.failed", level="warn", detail=str(why)[:120])
                if "hasn't started" in str(why):
                    return f"{why}.", DESK_VIA, None
            else:
                self.desk.opened("YouTube", ["youtube"])
                log_event("tube.playing")
                return f"Playing {name}.", DESK_VIA, None
        if any(step.kind in ("schedule", "handy", "weather", "remind") for step in self.desk.parse(text) or []):
            return None                     # the desk does these itself
        if not helper.is_job(text) or self._quick_fact(text) is not None:
            return None
        if offline:
            return "That needs the internet and I'm offline, so I haven't started.", DESK_VIA, None
        return self._start_job(text, recent)

    def _quick_fact(self, text: str) -> str | None:
        if not (self._receptionist.brains and self.config.gemini_mode == "live") or self.showoff.status().get("active"):
            return None
        if lookup.change_wanted(text) or lookup.coin_wanted(text) or lookup.news_wanted(text) is not None:
            return text
        if story := lookup.headline_meant(text):
            return story
        if time.monotonic() - self._looked_up[0] < 180 and (more := lookup.goes_on(text, self._looked_up[1])):
            return more
        if found := lookup.wanted(text):
            return found
        refused = no_path_request(text)
        return text if refused is not None and refused.area == "live info" and refused.whole and re.search(r"[a-z]", text) else None

    #: (when, the question) she last answered from the web.
    _looked_up: tuple[float, str] = (-1e9, "")

    async def _look_up(self, asked: str) -> str:
        async def think(prompt: str) -> str:
            if got := await self._receptionist.at_once(prompt, 7.0):
                return got[0]
            return str((await asyncio.wait_for(self._generate(prompt, purpose="user_turn", is_user_turn=True), 12)).text or "")
        began = time.monotonic()
        if money := lookup.change_wanted(asked):
            return (await asyncio.to_thread(lookup.change, *money))[0]
        if named := lookup.coin_wanted(asked):
            return (await asyncio.to_thread(lookup.coin, named))[0]
        if (about := lookup.news_wanted(asked)) is not None:
            return (await asyncio.to_thread(lookup.news, about))[0]
        said, ok = await lookup.answer(asked, f"{datetime.now():%A %-d %B %Y}", web=agent.web, think=think)
        # The first question stays the subject: "who scored", then "in what minute".
        self._looked_up = (time.monotonic(), re.sub(r"^.*? \((.*)\)$", r"\1", asked) if asked.endswith(")") else f"{asked}: {said[:160]}") if ok else (0.0, "")
        log_event("lookup", verdict="answered" if ok else "unsure", detail=f"s={time.monotonic() - began:.1f}")
        return said

    def _start_job(self, text: str, recent: list[dict]) -> tuple[str, str, str | None]:
        if self.showoff.status().get("active"):
            return "Not while I'm showing off to other people.", DESK_VIA, None
        said = "\n".join(f"{m.get('role')}: {str(m.get('text') or '')[:300]}" for m in recent[-4:]
                         if str(m.get("via") or "") not in (DESK_VIA, "gemini-file", "gemini-screen"))
        try:
            job = self.helper.begin(text, said)
        except RuntimeError:
            return "I'm already on two jobs. Ask me again when one is done.", DESK_VIA, None
        self._track_task(asyncio.create_task(self._finish_job(job)))
        log_event("helper.started", detail=f"job={job.number}")
        if helper.short_of_memory():
            return ("On it, but your laptop is nearly out of memory, so it may be slow. "
                    "Closing something would help."), DESK_VIA, None
        return "On it. I'll tell you when it's done.", DESK_VIA, None

    async def _build_for(self, text: str, *, offline: bool) -> str | None:
        """Building with Arena: she writes the prompts and tests what comes back."""
        wish, change = builder.wish_of(text), builder.CHANGE.match(text)
        plan = await asyncio.to_thread(self.builder.plan)
        back = plan is not None and builder.BACK.match(text)
        if plan is not None and builder.AGAIN.match(text):
            return await asyncio.to_thread(self.builder.again)
        if not (wish or back or change and plan):
            return None
        if offline:
            return "That needs the internet and I'm offline."
        if wish or change:
            going = (self.builder.start(wish) if wish
                     else self.builder.change(change["what"]))
            self._track_task(asyncio.create_task(self._say_later(going)))
            return "On it, I'm writing Arena a proper prompt. Give me a minute."
        found = await asyncio.to_thread(self.builder.brought, plan)
        if found is None:
            return "I don't see anything new in your Downloads. Download what Arena made, then tell me again."
        try:
            job = self.helper.begin("test the program Arena made")
        except RuntimeError:
            return "I'm already on two jobs. Ask me again when one is done."
        try:
            job.ask, known = await asyncio.to_thread(self.builder.test, plan, job.folder, found)
        except ValueError as why:
            self.helper.jobs.pop(job.number, None)
            return f"I can't test it: {why}."
        job.sealed = True
        self._track_task(asyncio.create_task(self._finish_build(job)))
        log_event("builder.testing", detail=f"job={job.number}; round={plan.round}; found={len(known)}")
        return f"Testing {found.name} against the {len(plan.checks)} checks. I'll tell you how it does."

    async def _say_later(self, going) -> None:
        try:
            text = await going
        except Exception as exc:
            log_event("builder.failed", level="error", detail=type(exc).__name__)
            text = "Something went wrong while I was on the Arena build. Ask me again."
        if text:
            self.sessions.append("assistant", text, channel="job", via="own-job", ts=iso_now())
            await self._tell(text)

    async def _finish_build(self, job) -> None:
        outcome = await self.helper.run(job)
        plan = await asyncio.to_thread(self.builder.plan)
        if job.stopped or plan is None:
            return
        if not outcome.ok and not (job.folder / builder.VERDICT).exists():
            await self._say_later(asyncio.sleep(0, outcome.said))
            return
        known = await asyncio.to_thread(builder.read_faults, job.folder / builder.BUILD)
        await self._say_later(self.builder.judge(plan, job.folder, known))

    async def _finish_job(self, job) -> None:
        """Run it, then say how it ended, when nobody is mid-sentence."""
        try:
            outcome = await self.helper.run(job)
        except Exception as exc:
            log_event("helper.failed", level="error", detail=type(exc).__name__)
            outcome = helper.Outcome(False, "I couldn't get that job going.", [])
        log_event("helper.finished", verdict="done" if outcome.ok else "not done",
                  detail=f"job={job.number}; files={len(outcome.files)}; s={time.monotonic() - job.began:.0f}; "
                         f"brains={','.join(sorted(set(self.helper.brain.used)))}")
        if job.stopped:
            return
        text = outcome.said
        if outcome.files:
            self.desk.show([job.folder / name for name in outcome.files])
        if self.disclosure.company():
            text = "That job is finished." if outcome.ok else "That job didn't finish."
        via = "own-job"
        if self._phone_turn.get() and job.personal:
            # Kept as a file answer is, so talk from the phone can't repeat it.
            via = "gemini-file"
        self.sessions.append("assistant", text, channel="job", via=via, ts=iso_now())
        if via != "own-job":
            text = ("That job is finished." if outcome.ok else "That job didn't finish.") + " It used your own things, so the details are on the laptop."
        await self.broadcast({"event": "job.finished", "id": job.number, "ok": outcome.ok})
        await self._tell(text)

    async def _tell(self, text: str) -> None:
        """Say something unasked, once nobody is mid-sentence."""
        if self._phone_turn.get() and await self._to_phone(text):
            return
        for _ in range(20):
            if not self._calling_now():
                break
            await asyncio.sleep(3)
        if not self.presence.status().enabled:
            await self._maybe_speak_reply(text, {"speak": True})

    def _job_waits(self, job) -> None:
        log_event("helper.waiting", detail=f"job={job.number}")
        text = "My free models are used up for now. I've kept my place and I'll carry on when one is back."
        self.sessions.append("assistant", text, channel="job", via="own-job", ts=iso_now())
        self._track_task(asyncio.create_task(self._tell(text)))

    async def _job_asks(self, job, question: str) -> bool:
        """A job wants to press or type something that matters. Silence is a no."""
        busy = self._job_question is not None and not self._job_question.done()
        if (busy or job.stopped or self.disclosure.company() or self.presence.status().enabled
                or self.showoff.status().get("active") or is_halted(self.config.socket_path.parent)):
            return False
        waiting = self._job_question = asyncio.get_running_loop().create_future()
        self.sessions.append("assistant", question, channel="job", via="own-job", ts=iso_now())
        await self.broadcast({"event": "job.question", "id": job.number})
        try:
            away = self._phone_turn.get()
            await self._tell(question + (" Reply yes or no." if away else " Say Tiema, yes, or no."))
            said = await asyncio.wait_for(waiting, 600 if away else 180)
        except TimeoutError:
            said = False
        finally:
            self._job_question = None
        log_event("helper.asked", verdict="yes" if said else "no", detail=f"job={job.number}")
        return said

    async def _job_reads(self, url: str) -> str:
        """A page for a background job, through the same guarded reader as ever."""
        got = await self.reach.fetch(url)
        if got.doc is None:
            return f"Error: couldn't read that page ({got.terminal.value}). Try another."
        return f"{got.doc.title}\n{got.doc.text}"

    async def _job_writes(self, job, to: str, subject: str, body: str) -> tuple[str, bool]:
        """Open a written email in their own Gmail, filled in. Nothing here can send it."""
        if (job.number not in self.helper.jobs or job.stopped or is_halted(self.config.socket_path.parent)
                or self.showoff.status().get("active")):
            return "", False
        fields, how = {"view": "cm", "fs": "1", "to": to, "su": subject, "body": body}, ""
        address = "https://mail.google.com/mail/?" + urlencode(fields, quote_via=quote)
        if len(address) > 6000:         # longer than Gmail takes in an address
            if not (await asyncio.to_thread(copy_text, body))["copied"]:
                return "", False
            how = "It was too long to fill in, so I copied it: paste it into the message."
            address = "https://mail.google.com/mail/?" + urlencode({**fields, "body": ""}, quote_via=quote)
        done = await asyncio.to_thread(self.desk._do_url, address, "Gmail")
        log_event("helper.email", verdict="opened" if done.ok else "failed")
        return how, done.ok

    async def _job_does(self, job, command: str) -> tuple[str, bool]:
        """One laptop command from a background job. Checked here, not by the model."""
        if job.number not in self.helper.jobs or job.stopped:
            return "that job is over", False
        if is_halted(self.config.socket_path.parent) or self.showoff.status().get("active"):
            return "the laptop is not to be touched right now", False
        done = await asyncio.to_thread(self.desk.for_job, command, job.folder)
        log_event("helper.laptop", verdict="done" if done.ok else "refused", detail=done.kind)
        return done.text, done.ok

    async def _do_instead(self, reply: str, text: str) -> tuple[str, str, str | None] | None:
        """"Just say circle the word blueprint": she understood, so she does it.

        Only words the user really said count, and `picked` still asks first
        about anything that is not easily undone."""
        for command in tooluse.told_to_say(str(reply or "")):
            if (words := sight.parse(command)) and not tooluse.made_up(words, text):
                log_event("tooluse.rescued", detail="sight")
                return await self._show_for(command)
            if tooluse.sounds_like_a_job(text) and not tooluse.made_up(command, text):
                done = await asyncio.to_thread(self.desk.picked, [command], text)
                if done is not None:
                    log_event("tooluse.rescued", detail="desk")
                    return done.text, DESK_VIA, None
        return None

    def _can_do(self, text: str) -> bool:
        """She would act on these words as they stand, without a model."""
        from .intents import route

        steps = self.desk.parse(text)
        return bool(steps and all(s.kind != "unknown" for s in steps)) or helper.is_job(text) or route(text) is not None

    def _harmless(self, commands: list[str]) -> bool:
        """The same tomorrow as today, and undone in a second."""
        steps = [step for command in commands for step in self.desk.parse(command) or [None]]
        return all(s is not None and s.kind in ("level", "mute", "media", "app", "screenshot") for s in steps)

    def _learn_from(self, text: str) -> tuple[str | None, str]:
        """(her answer if they were teaching her, the request as they mean it)."""
        at, before = self._said_last
        self._said_last = (time.monotonic(), text)
        if time.monotonic() - at > 90:
            before = ""
        if (taught := self.learned.taught(text, self._can_do)) is not None:
            log_event("learned.taught")
            return taught, text
        if before and helper.UNHAPPY.match(text):
            self.learned.wrong(before)
        if before and (instead := self.learned.corrected(text, before, self._can_do)):
            log_event("learned.corrected")
            return None, instead
        return None, self.learned.means(text)

    async def _pick_for(self, text: str, recent: list[dict], *, offline: bool, surely: bool = False
                        ) -> tuple[str, str, str | None] | None:
        """Loose speech that sounds like a job: one model call to put it in her
        commands, checked by code. None means it was conversation after all."""
        if tooluse.words_only(text):
            self._tool_asked = None
            return None
        asked = self._tool_asked and time.monotonic() - self._tool_asked[0] < 90
        before = self._tool_asked[1] if asked else ""
        self._tool_asked = None
        if not before and (known := self.learned.known(text)):
            done = await asyncio.to_thread(self.desk.picked, known, text)
            if done is not None and done.ok:
                log_event("learned.known")
                return done.text, DESK_VIA, None
        if offline or not (asked or surely or tooluse.sounds_like_a_job(text)):
            return None
        turns = [(str(m.get("role")), str(m.get("text") or "")) for m in recent
                 if str(m.get("via") or "") not in (DESK_VIA, "gemini-file", "gemini-screen")
                 and not (m.get("role") == "assistant" and tooluse.denies(str(m.get("text") or "")))]
        if before:
            turns.append(("user", before))
        prompt = tooluse.prompt(text, turns, screen=bool(self.desk.screen),
                                whatsapp=bool(self.desk.whatsapp),
                                now=f"{datetime.now():%A %H:%M}", jobs=self.helper.ready())
        try:
            quick = await self._translator.at_once(prompt) if self.config.gemini_mode == "live" else None
            result = (SimpleNamespace(text=quick[0], model=quick[1]) if quick else
                      await self._generate(prompt, purpose="user_turn", is_user_turn=True))
        except Exception as exc:        # it only helps; the chat turn still answers
            log_event("tooluse.failed", level="warn", detail=type(exc).__name__)
            return None
        if self.helper.ready() and not helper.only_talking(text) and tooluse.wants_job(str(result.text or "")):
            return self._start_job(text, recent)
        commands, ask = tooluse.read(str(result.text or ""))
        if commands:
            done = await asyncio.to_thread(self.desk.picked, commands, f"{before} {text}")
            log_event("tooluse.picked", verdict="refused" if done is None else "done",
                      detail=f"commands={len(commands)}")
            if done is not None and done.ok and not before and self._harmless(commands):
                await asyncio.to_thread(self.learned.picked, text, commands)
            return (done.text, DESK_VIA, result.model) if done is not None else None
        if ask:
            self._tool_asked = (time.monotonic(), f"{before} {text}".strip()[-300:])
            return ask, DESK_VIA, result.model
        log_event("tooluse.picked", verdict="none")
        return None

    #: (when, the words) she last looked for, so "try again" looks again.
    _looked_for: tuple | None = None
    #: (asked at, the request) while she waits for a missing detail.
    _tool_asked: tuple | None = None

    def _desk_areas(self) -> frozenset:
        extra = {name for name, on in (("screen", self.desk.screen),
                                       ("whatsapp", self.desk.whatsapp)) if on}
        return DESK_AREAS | extra if self.desk.enabled else frozenset()

    def _wake_reminders(self) -> None:
        """Called from the desk's worker thread when a reminder is added."""
        loop = self._reminder_loop_ref
        if loop is not None:
            loop.call_soon_threadsafe(self._reminder_wake.set)

    _reminder_loop_ref = None

    async def _phone_line_loop(self) -> None:
        """Collect what the owner wrote to her WhatsApp number, while this laptop is on."""
        from .phone_line import PhoneLine

        settings = self.config.section("whatsapp_line")
        try:
            line = PhoneLine(str(settings.get("url") or ""), self.config.config_path.parent / "whatsapp.env",
                             self.config.data_dir / "whatsapp-line", desk=self.desk, queue=self.cloud_queue,
                             store=self.store, chat=partial(self._phone_chat_wait, asyncio.get_running_loop()),
                             reception=self._reception_desk(asyncio.get_running_loop()),
                             owner_texts=settings.get("owner_texts") is not False,
                             console=partial(self._console_wait, asyncio.get_running_loop()) if settings.get("console") is True else None)
            self._phone = line
        except Exception as exc:
            log_event("phone.line", level="error", verdict="off", detail=type(exc).__name__)
            return
        every, failed, talked = max(3.0, float(settings.get("every_s") or 5)), 0, -1e9
        while True:
            if not (self.mode_manager.status(refresh=False).is_offline
                    or is_halted(self.config.socket_path.parent) or self.showoff.status().get("active")):
                try:
                    for news in await asyncio.to_thread(line.tick):
                        await self._phone_news(news)
                        talked = time.monotonic()
                    failed = 0
                except Exception as exc:
                    failed += 1
                    if failed in (1, 20):
                        log_event("phone.line", level="warn", verdict="unreachable",
                                  detail=f"{type(exc).__name__} {type(exc.__cause__).__name__}")
            # Quicker while they are texting back and forth.
            pace = 0.3 if line.waits and not failed else min(2.0, every) if not failed and time.monotonic() - talked < 180 else every
            # One dropped question is common and means nothing: ask again at once.
            await asyncio.sleep(0.5 if failed == 1 else min(600.0, pace * 2 ** min(failed - 1, 5)) if failed else pace)

    _phone = None

    def _reception_desk(self, loop):
        from .reception import Reception

        def think(prompt: str) -> str:
            return asyncio.run_coroutine_threadsafe(self._reception_words(prompt), loop).result(25)
        if self._front_desk is None:            # one drawer for each person, whichever way they write
            self._front_desk = Reception(self.config.data_dir / "whatsapp-line" / "guests.json", self.desk._owner().split()[0], think)
            self._front_desk.think_friend = lambda prompt: asyncio.run_coroutine_threadsafe(self._friend_words(prompt), loop).result(30)
        return self._front_desk

    _front_desk = None
    _insta = None

    async def _friend_words(self, prompt: str) -> str:
        """For someone who came to talk: the model with the better voice first. The prompt is all it gets."""
        if self.config.gemini_mode == "live":
            with contextlib.suppress(Exception):
                made = await asyncio.wait_for(self._generate(prompt, purpose="user_turn", is_user_turn=True), 14)
                if str(made.text or "").strip():
                    return str(made.text)
        from .reception import swahili

        theirs = re.findall(r"^Them: (.*)$", prompt.rsplit("THE CHAT SO FAR:", 1)[-1], re.M)[-2:]
        if swahili(" ".join(theirs)):       # Groq's models write nonsense in it; better a little later
            return ""
        got = await self._receptionist.at_once(prompt, 10.0)
        return got[0] if got else ""

    async def _insta_line_loop(self) -> None:
        """Answer the people who message her on Instagram, while this laptop is on."""
        from .insta_line import InstagramError, InstaLine

        every = max(2.0, float(self.config.section("instagram_line").get("every_s") or 4))
        line = self._insta = InstaLine(self.config.config_path.parent / "instagram.env", self.config.data_dir / "instagram-line" / "state.json",
                                       reception=self._reception_desk(asyncio.get_running_loop()))
        failed, talked = 0, -1e9
        while True:
            pause = every if time.monotonic() - talked < 300 else every * 2
            if not (self.mode_manager.status(refresh=False).is_offline
                    or is_halted(self.config.socket_path.parent) or self.showoff.status().get("active")):
                try:
                    if not await asyncio.to_thread(line.ready):
                        pause = 30.0
                    else:
                        for news in await asyncio.to_thread(line.tick):
                            await self._phone_news(news)
                        if line.busy:
                            talked = time.monotonic()
                    failed = 0
                except Exception as exc:
                    failed += 1
                    out = isinstance(exc, InstagramError) and exc.signed_out
                    if failed in (1, 20):
                        log_event("insta.line", level="error" if out else "warn", verdict="signed out" if out else "unreachable",
                                  detail=str(exc) if isinstance(exc, InstagramError) else type(exc).__name__)
                    pause = 600.0 if out else min(600.0, pause * 2 ** min(failed, 6))
            await asyncio.sleep(pause)

    async def _reception_words(self, prompt: str) -> str:
        """The words for a guest. The prompt is all it gets: no memory, no chat, no tools."""
        # Groq's models write nonsense in Swahili; Gemini doesn't.
        from .reception import swahili

        theirs = re.findall(r"^Them: (.*)$", prompt.rsplit("THE CHAT SO FAR:", 1)[-1], re.M)[-3:]
        in_swahili = bool(theirs) and (swahili(theirs[-1]) or len(theirs[-1].split()) < 3 and swahili(" ".join(theirs)))
        if self.config.gemini_mode == "live":           # the one with the wit first; it usually takes a second
            with contextlib.suppress(Exception):
                made = await asyncio.wait_for(self._generate(prompt, purpose="user_turn", is_user_turn=True), 9 if in_swahili else 4)
                if str(made.text or "").strip():
                    return str(made.text)
            if not in_swahili and (got := await self._receptionist.at_once(prompt, 6.0)):
                return got[0]
        made = await asyncio.wait_for(self._generate(prompt, purpose="user_turn", is_user_turn=True), 12)
        return str(made.text or "")

    async def _for_guests(self, text: str) -> str | None:
        """"Who texted me?" and "tell Brian I'm free at 6"; None for anything else."""
        from .reception import for_owner, shown

        line = self._phone if self._phone is not None and self._phone.reception is not None else self._insta
        if line is None or (asked := for_owner(text, line.reception)) is None:
            return None
        do, people, words = asked
        if do == "list":
            return ("That's private. Ask me when we're alone." if self.disclosure.company()
                    else line.reception.summary())
        if len(people) > 1:
            return f"Which one: {' or '.join(shown(p) or 'the one with no name' for _, p in people[:4])}?"
        if do == "name":
            was = shown(people[0][1])
            return f"{was} is {line.reception.rename(people[0][0], words)} now."
        if people[0][0].startswith("ig:"):
            line = self._insta
        if line is None:
            return "Instagram isn't connected right now, so I kept the question."
        return await asyncio.to_thread(line.tell, people[0][0], words)

    def _console_wait(self, loop, said: str, mid: str) -> str:
        return asyncio.run_coroutine_threadsafe(self._phone_console(said, mid), loop).result(150)

    #: Answers with these in them stay on the laptop: mail, files, the screen.
    _STAYS_HERE = ("gemini-file", "gemini-screen")

    async def _phone_console(self, said: str, mid: str) -> str:
        """The owner, on their own number: a whole turn, as if they were at the laptop."""
        if _BRIEF_NOW.match(said):
            return "Your brief has your mail in it, so I only say it at the laptop."
        if any(step.kind == "screen" and step.args.get("do") in ("windows", "look", "front")
               for step in await asyncio.to_thread(self.desk.parse, said) or []):
            return "What's on your screen stays on the laptop. Ask me there."
        self._phone_turn.set(mid)
        before = {r["id"] for r in self.store.reminders()}
        got = await self._ask({"text": said, "speak": False})
        if set_here := {r["id"] for r in self.store.reminders()} - before:
            held = json.loads(self.store.get_state("phone_reminders") or "[]")
            self.store.set_state("phone_reminders", json.dumps(sorted({*held, *set_here})[-50:]))
        if got.get("via") in self._STAYS_HERE:
            return "I have it, but what's in your files and on your screen stays on the laptop. Ask me there."
        yes_or_no = self.desk._waiting and self.desk._waiting[1] is not None
        return str(got.get("reply") or "") + (" Reply yes or no." if yes_or_no else "")

    _phone_told = 0

    async def _to_phone(self, text: str) -> bool:
        """Something that came later (a job's end, its question) to whoever asked from the phone."""
        self._phone_told += 1
        if self._phone is None:
            return False
        try:
            await asyncio.to_thread(self._phone.backend.say, text,
                                    f"{self._phone_turn.get()}:later:{int(time.time())}:{self._phone_told}")
            return True
        except Exception as exc:
            log_event("phone.reply", level="warn", verdict="not sent", detail=type(exc).__name__)
            return False

    def _phone_chat_wait(self, loop, said: str) -> str:
        """`_phone_chat`, for the thread that collects the messages."""
        return asyncio.run_coroutine_threadsafe(self._phone_chat(said), loop).result(60)

    async def _phone_chat(self, said: str) -> str:
        """Conversation over WhatsApp. A phone can be lost or borrowed, so she is
        given only what was said on WhatsApp: no memory, files, mail or home chats."""
        decision = self.governor.decide(TurnContext(user_text=said))
        turns = [m for m in self.store.recent_messages(60) if m["channel"] == "phone" and str(m["via"] or "") != DESK_VIA][-8:]
        wit = not decision.serious_gate and wit_allowed(said, self._plain_replies)
        self._plain_replies = 0 if wit else self._plain_replies + 1
        character = character_note(self.governor.profile, decision, wit=wit,
                                   game=in_game(said, "\n".join(str(m["text"]) for m in turns)))
        if character and not decision.serious_gate and (set_to := manner(self.governor.candour, self.governor.verbosity)):
            character += "\n\n" + set_to
        body = "".join(f"{m['role']}: {m['text']}\n" for m in turns)
        prompt, settings = build_chat_prompt(
            (f"Recent messages on WhatsApp:\n{body}\nUser: " if body else "") + said, decision=decision,
            limits_note=limits_note(frozenset({"reminders"})), character=character,
            daemon_facts=(clock_note(said),
                          "They are texting you on WhatsApp from their phone. Here you can chat, set and list reminders, and say how "
                          "the laptop is doing: code around you does those, and it didn't take this message for one, so if they want "
                          "one, say how to ask, like \"remind me to eat at 6\". You can't open, send, find or look up anything from here, and you have done nothing."))
        made = await self._generate(prompt, gen_config=settings, purpose="user_turn", is_user_turn=True)
        reply = str(made.text or "")
        return undersold(reply, {"reminders"}) or honest_reply(reply, said, context=body)["text"].strip()

    async def _phone_news(self, news: dict) -> None:
        """Shown, never spoken: it can come at any hour."""
        if news["kind"] == "console":           # the turn kept its own record
            return
        if news["kind"] == "guest":
            self._track_task(asyncio.create_task(self._guest_wrote(bool(news.get("urgent")))))
            return
        if news["kind"] == "chat":
            self.sessions.append("user", news["said"], channel="phone", ts=iso_now())
            self.sessions.append("assistant", news["text"], channel="phone", via="gemini", ts=iso_now())
            return
        if news["kind"] == "plan":
            # A stranger's words go in a file, not in her conversation.
            file = Path.home() / "Tiema Jobs" / "WhatsApp messages.md"
            file.parent.mkdir(exist_ok=True)
            file.touch(mode=0o600)
            who = str(news["plan"].get("display_name_claimed") or "someone")
            turns = "\n".join(f"> {str(t)[:500]}" for t in news["plan"].get("turns") or [])
            with file.open("a") as out:
                out.write(f"\n## {datetime.now():%A %-d %B, %H:%M}, says they are {who}\n{turns}\n")
            text = "Someone left you a plan on WhatsApp. It's in WhatsApp messages, in your Tiema Jobs folder."
        else:
            text = f"From your WhatsApp: {news['text']}"
        self.sessions.append("assistant", text, channel="phone", via=DESK_VIA, ts=iso_now())

    async def _reminder_loop(self) -> None:
        """Deliver reminders when due, including any missed while switched off."""
        self._reminder_loop_ref = asyncio.get_running_loop()
        while True:
            self._reminder_wake.clear()
            wait = 30.0         # short enough that waking from sleep is noticed
            try:
                for reminder in self.store.reminders(due_by=time.time()):
                    await self._deliver_reminder(reminder)
                upcoming = self.store.reminders()
                if upcoming:
                    wait = min(wait, max(0.2, upcoming[0]["due"] - time.time()))
            except Exception as exc:      # one bad row must not stop the others
                print(f"[assistd] reminder check failed: {exc}", flush=True)
            try:
                await asyncio.wait_for(self._reminder_wake.wait(), wait)
            except TimeoutError:
                pass

    def _finish_reminder(self, reminder: dict, status: str) -> None:
        from .desk import next_due

        if reminder.get("every"):
            due = next_due(reminder["every"], datetime.fromtimestamp(reminder["due"]),
                           datetime.now())
            self.store.repeat_reminder(reminder["id"], due.timestamp(), status)
        else:
            self.store.close_reminders([reminder["id"]], status)

    async def _do_scheduled(self, reminder: dict) -> None:
        """A job or brief whose time has come. If she can't now, ten minutes later."""
        brief, late = reminder["kind"] == "brief", time.time() - reminder["due"]
        if brief and late > 6 * 3600:           # a morning brief at night is no use
            self._finish_reminder(reminder, "failed")
            return
        busy = (is_halted(self.config.socket_path.parent) or self.showoff.status().get("active")
                or self.mode_manager.status(refresh=False).is_offline)
        if not busy and not brief:
            try:
                job = self.helper.begin(reminder["text"])
            except RuntimeError:
                busy = True
            else:
                self._finish_reminder(reminder, "done")
                self._track_task(asyncio.create_task(self._finish_job(job)))
                log_event("helper.started", detail=f"job={job.number}; scheduled")
                return
        if busy:
            if self.store.retry_reminder(reminder["id"], time.time() + 600) >= 36:
                self._finish_reminder(reminder, "failed")
                await self._tell("I couldn't get to something you scheduled. Ask me what's scheduled.")
            return
        self._finish_reminder(reminder, "done")
        if self.disclosure.company():
            await self._tell("Your brief is ready. Ask me for it when you're alone.")
            return
        self._track_task(asyncio.create_task(self._say_brief()))

    async def _say_brief(self) -> None:
        text = await self._brief()
        self.sessions.append("assistant", text, channel="job", via="gemini-file", ts=iso_now())
        await self._tell(text)

    def _not_reached(self, missing: list[str]) -> str:
        """Which mail, by the name he gave it, and what brings it back."""
        names = {str(v).lower(): str(k) for k, v in (self.config.section("mail").get("names") or {}).items()}
        if len(named := [names[a] for a in missing if a in names]) == len(missing):
            return f"I couldn't reach your {' or '.join(named)} mail. Open that Chrome profile and ask me again."
        return f"I couldn't reach {len(missing)} of your mail accounts just now."

    #: How often she looks at the mail while Chrome is open, so a brief is quick and outlives it.
    MAIL_EVERY_S = 20 * 60.0

    async def _mail_loop(self) -> None:
        while True:
            await asyncio.sleep(30 if not self.mailbox._kept else self.MAIL_EVERY_S)
            if self.mode_manager.status(refresh=False).is_offline or is_halted(self.config.socket_path.parent):
                continue
            try:
                await asyncio.wait_for(self.mailbox.unread(whole=True, patient=True), 90)
            except Exception as exc:
                log_event("mail.look", level="warn", detail=type(exc).__name__)

    async def _brief(self, *, offline: bool = False) -> str:
        """Today from her own notes, then what the unread mail means. Mail goes to Google only."""
        now = datetime.now()
        parts, ends = [f"It's {now:%A, %-d %B}."], now.replace(hour=23, minute=59, second=59).timestamp()
        today = [r for r in self.store.reminders(due_by=ends) if r["kind"] != "brief"]
        if today:
            parts.append("Today: " + "; ".join(
                f"{r['text']} at {datetime.fromtimestamp(r['due']):%-I:%M %p}" for r in today[:8]) + ".")
        else:
            parts.append("No reminders today.")
        if self.mailbox is not None and self.mailbox.wanted and not offline:
            letters, held, missing = await self.mailbox.unread(whole=True)
            if letters:
                try:
                    result = await self._generate(mailbox.ask_about(
                        letters, today=f"{now:%A %-d %B %Y}", owner=self.helper.owner), purpose="user_turn", is_user_turn=True)
                    parts.append(str(result.text or "").strip() or "I couldn't sum up your mail.")
                except Exception as exc:
                    log_event("brief.failed", level="warn", detail=type(exc).__name__)
                    parts.append(f"You have {len(letters)} unread emails, but I couldn't sum them up.")
            elif not missing:
                parts.append("No new mail.")
            if held:
                parts.append(f"{held} more {'looks' if held == 1 else 'look'} private, so I left {'it' if held == 1 else 'them'} to you.")
            if missing:
                parts.append("I read your mail through Chrome, and it's closed. Open it and ask me again." if not letters and len(missing) == len(self.mailbox.wanted) and not mailbox.chrome_open()
                             else self._not_reached(missing))
            if since := min(getattr(self.mailbox, "stale", {}).values(), default=0):
                parts.append(f"Some of that mail is from {datetime.fromtimestamp(since):%-I:%M %p}, when I last reached it.")
            log_event("brief.made", detail=f"letters={len(letters)}; held={held}; missing={len(missing)}")
        return " ".join(parts)

    async def _deliver_reminder(self, reminder: dict) -> None:
        from .initiative import notify_reminder

        if reminder.get("kind"):
            await self._do_scheduled(reminder)
            return
        late = time.time() - reminder["due"]
        text = ("You have a reminder." if self.disclosure.company()
                else reminder["text"][:1].upper() + reminder["text"][1:] + ".")
        if late > 120 and not reminder["tries"]:
            due = datetime.fromtimestamp(reminder["due"])
            text = f"Late, this was for {due:%-I:%M %p}: {text}"
        problem = await asyncio.to_thread(notify_reminder)
        if problem:
            tries = self.store.retry_reminder(reminder["id"], time.time() + 30)
            log_event("reminder.failed", level="error", verdict="retrying",
                      detail=f"reminder={reminder['id']}; try={tries}; {problem[:120]}")
            if tries == 1:
                await self._maybe_speak_reply(text, {"speak": True})
            if tries >= 20:
                self._finish_reminder(reminder, "failed")
            return
        self._finish_reminder(reminder, "done")
        if reminder["id"] in json.loads(self.store.get_state("phone_reminders") or "[]"):
            token = self._phone_turn.set(f"reminder{reminder['id']}")
            await self._to_phone(text)
            self._phone_turn.reset(token)
        log_event("reminder.delivered", verdict="shown",
                  detail=f"reminder={reminder['id']}; late_s={late:.0f}")
        await self.broadcast({"event": "reminder.due", "id": reminder["id"]})
        if not self.presence.status().enabled:
            await self._maybe_speak_reply(text, {"speak": True})

    async def _mail(self, params: dict) -> dict:
        """Which accounts she can see, and how much is waiting. Never what it says."""
        if self.mailbox is None:
            return {"on": False}
        accounts = await self.mailbox.accounts()
        letters, held, missing = await self.mailbox.unread()
        return {"on": True, "profiles": self.mailbox.profiles, "accounts": accounts, "read": list(self.mailbox.wanted),
                "unread": len(letters), "held_back": held, "not_reached": missing}

    async def _tasks(self, params: dict) -> dict:
        limit = max(1, min(1000, int(params.get("limit") or 200)))
        return {"tasks": self.store.task_log(limit)}

    async def _vault_loop(self) -> None:
        """Once a day, a locked copy of her memory goes online, once the owner has set its password."""
        from . import vault

        key_file, wait = self.config.config_path.parent / "vault.key", 300
        while True:
            await asyncio.sleep(wait)
            wait = 1800
            if (self._phone is None or self.mode_manager.status(refresh=False).is_offline
                    or not vault.due(key_file, self.store.get_state("vault_at"), time.time())):
                continue
            try:
                sheet = await asyncio.to_thread(vault.back_up, self.config.data_dir, self.config.config_path, key_file, self._phone.backend)
                self.store.set_state("vault_at", str(sheet["made"]))
                log_event("vault.made", detail=f"parts={sheet['parts']}; bytes={sheet['size']}")
            except Exception as exc:
                log_event("vault.failed", level="warn", detail=type(exc).__name__)

    async def _knock_due_loop(self) -> None:
        """Wake the user's own commitments when they come due (§19.2).

        This is NOT time-based initiative: the loop only re-reads snoozes the
        user created via "later". A topic she invented has no row to wake.
        """
        while True:
            try:
                await self._knock_due({})
            except Exception as exc:      # a bad row must not kill the loop
                print(f"[assistd] knock due-check failed: {exc}", flush=True)
            await asyncio.sleep(60)

    async def _knock_due(self, params: dict) -> dict:
        raised = []
        for knock in self.initiative.check_due():
            # BH-K9: see _knock_raise — knock delivery runs subprocesses;
            # never on this event loop, never outside the speaking gate.
            knock_emit = self.knock_signal.emit
            if self.presence.status().enabled:
                signal = knock_emit(knock, class_mode=True)
            else:
                self._set_speaking(True)
                try:
                    signal = await asyncio.to_thread(
                        knock_emit, knock, class_mode=False)
                finally:
                    self._set_speaking(False)
            knock = self._knock_dict(knock)
            raised.append(knock)
            await self.broadcast({"event": "knock.raised", "knock": knock,
                                  "signal": signal})
        return {"raised": raised, "count": len(raised)}

    async def _initiative_status(self, params: dict) -> dict:
        return {"initiative": self.initiative.status(),
                "class_mode": self.presence.status().as_dict()}

    # -- hotword: wake-knock model (never straight hit->listening) ----------
    def _hotword_capture_factory(self):
        """Always-on capture for the wake path (production mic path)."""
        if os.environ.get("ASSIST_CAPTURE", "").strip().lower() in (
                "simulated", "mock", "fake"):
            # Same hermeticity seam as ptt.start (owner order 2026-10-26):
            # bug6-class tests never open the real mic, wake path included.

            return _capture_cls("SimulatedCapture")(speech_frames=100_000,
                                    frame_ms=int(self.config.section(
                                        "capture").get("chunk_ms", 30)),
                                    realtime=True)

        capture_cfg = self.config.section("capture")
        target = (capture_cfg.get("mic_target")
                  or self.config.section("meeting").get("mic_target") or None)
        # BH-K7: the constructor takes frame_ms (this said chunk_ms — a
        # TypeError on every real hotword start, invisible to tests that
        # replace the factory), and the [hotword] stall timeout must reach
        # the capture or a wedged pw-record streams for the 8s default.
        return _capture_cls("PipeWireCapture")(
            target=target or None,
            sample_rate=int(capture_cfg.get("sample_rate", 16000)),
            frame_ms=int(capture_cfg.get("chunk_ms", 30)),
            stall_timeout_s=float(
                self.config.section("hotword").get("stall_timeout_s", 2.0)))

    # -- the verified hit -> listening seam (round Z) -----------------------
    def _wake_capture_busy(self) -> str | None:
        """Why the microphone may NOT be handed to a wake session, or None.

        Half-duplex is answered from state this daemon already owns — no new
        probe, no new lock. `_MutedCapture` (her own voice still playing) and
        PTT (a press, or a released press still transcribing) both hold the
        mic; a second capture may never open over either.
        """
        if self.is_speaking():
            return "muted"
        # A PTT press that is still transcribing holds the mic even after
        # `_ptt_session_id` is cleared (it outlives the release), so BOTH
        # signals are read — neither alone is the whole answer.
        # The id itself stays after the press is over, so results can be fetched:
        # taking it for a live press left her deaf from the first Win+N
        # until she was restarted (2026-12-26).
        starting = (self._ptt_session_id is not None and self._ptt_released_at is None
                    and self._ptt_session_id not in self._ptt_results)
        if self._dictation_task is not None or starting or self._ptt_finishing:
            return "ptt"
        return None

    async def _wake_listen_after_feed(self, result) -> None:
        """Act on `WakeGuard.feed()`'s return value — the one verified seam.

        FAIL CLOSED, in this order, before a single byte moves:

        1. only a VERIFIED ATTENDING outcome (never `uncertain`, never an
           unverified/short/replayed window, never a wake-only hit, never an
           exception) may even be considered;
        2. an unavailable scorer or an unconfigured guard means no session, no
           state change, no reply — the guard already answered idly;
        3. a busy microphone drops the session SILENTLY: zero sessions, zero
           outbound bytes, and no `capture.state` event, so a stranger cannot
           learn the mic was consulted.

        Only past all three does the contract's `verifying` -> `open` pair go
        out, and the session it opens is bounded by `_wake_listen_session`.
        """
        if not _is_verified_attending(result):
            return                      # uncertain / unverified / refused
        if getattr(self.wake_guard, "state", None) != ATTENDING:
            return                      # the guard must agree, not just the dict
        if (self._wake_capture_busy() is not None       # rule 3: dropped silently
                or (self._wake_listen_task is not None  # one session at a time
                    and not self._wake_listen_task.done())):
            # Left in ATTENDING the guard ignores every later hit and keeps
            # the audio, so a dropped request must still be closed (BUG-B8).
            self.wake_guard.endpoint_closed()
            return
        # Rule 4: a VERIFIED hit is the only thing that may reach the wire
        # with "verifying", and it is followed by exactly one "open".
        await self._emit_capture_state("verifying", reason="owner voice")
        try:
            opened = self.wake_guard.open_listening(fresh=False)
        except Exception as exc:
            # A refusal, a race, a broken guard: no session. The guard's own
            # state machine is the authority; this path never forces it. The
            # console is told the pipeline is closed again — not left at
            # "verifying" over a microphone that was never opened.
            self._wake_log("wake.listen_refused",
                           error=f"{type(exc).__name__}: {exc}"[:200])
            self.wake_guard.endpoint_closed()
            await self._emit_capture_state("released", reason="wake session refused")
            return
        if not isinstance(opened, dict) or opened.get("open") != "listening":
            # Class mode answers "console", not "listening" — an honest
            # non-session, and nothing to run.
            self.wake_guard.endpoint_closed()
            await self._emit_capture_state("armed", reason="wake opened the console")
            return
        await self._emit_capture_state("open", reason="wake verified")
        self._start_wake_listen()

    def _start_wake_listen(self) -> None:
        """Run the opened session against the SAME frame stream (no second capture).

        The hotword loop hands every subsequent frame to this session's queue;
        nothing here spawns `pw-record` a second time, so the mic has exactly
        one owner. A bounded queue is the stall detector: if the reader falls
        behind, the session closes instead of buffering audio.
        """
        session = getattr(self.wake_guard, "session", None)
        if session is None:
            return
        # The ladder is the guard's — the SAME `SilenceLadder` dictation uses,
        # built by `_open_listening`. It is clamped here, before a single frame
        # is observed, because this session transcribes no words: an unclamped
        # 30 s window plus grace would hold the microphone for 38 s per hit.
        # `grace_s`, `resume_s` and the silent-close rule are honoured as
        # configured — the session ends on silence, exactly as dictation does.
        ladder = getattr(session, "ladder", None)
        if ladder is not None:
            try:
                ladder.checkin_after_s = min(float(ladder.checkin_after_s),
                                             WAKE_LISTEN_WINDOW_S)
            except (TypeError, ValueError, AttributeError):
                pass
        self._wake_listen_stop = asyncio.Event()
        source = _WakeFrameSource(
            stop=self._wake_listen_stop,
            ceiling_s=self._wake_listen_ceiling_s())
        self._wake_listen_source = source
        self._wake_listen_session_id = str(
            getattr(session, "session_id", "") or "") or None
        self._wake_listen_task = self._track_task(
            asyncio.create_task(self._wake_listen_session(session, source)))

    def _wake_listen_ceiling_s(self) -> float:
        """The hard ceiling on a wake session, in seconds of captured audio.

        Always the code constant: this is the one bound in the wake path that
        may not be talked out of working, so no config value can raise it to
        "unbounded" and no poisoned value can lower it into a zero-length
        session.
        """
        return float(WAKE_LISTEN_CEILING_S)

    def _wake_listen_feed(self, frame: bytes) -> bool:
        """Hand one always-on frame to an open wake session (drop when full)."""
        source = self._wake_listen_source
        if source is None:
            return False
        return source.offer(frame)

    def _wake_listen_abort(self, reason: str) -> None:
        """Stop a running wake session from outside the loop (hotword stop)."""
        if self._wake_listen_stop is not None:
            self._wake_listen_stop.set()
        self._wake_listen_source = None
        self._wake_log("wake.listen_abort", reason=reason)

    async def _wake_listen_session(self, session, source) -> None:
        """One bounded command session: frames in, `SilenceLadder` out.

        Bounded three ways, all of them enforced here: the ceiling the frame
        source raises at, the ladder's silent close on audio time, and a
        stop event from `hotword.stop`. Every exit releases the microphone
        (the guard's buffers are zeroed) and emits exactly one
        `capture.state`.
        """
        session_id = self._wake_listen_session_id
        closed_by = "ceiling"
        heard, spoken = bytearray(session.head), 0      # RAM only
        # Checked while they are still talking, so it costs no waiting.
        called = asyncio.ensure_future(asyncio.to_thread(
            self._wake_called, session.wake + session.head[:WAKE_SAMPLE_RATE * 2]))
        line = asyncio.ensure_future(self._wake_line(called))
        try:
            ladder = session.ladder
            gain = _quiet_voice_gain(session.wake + session.head)
            waiting = getattr(self.wake_guard, "only_called", False) is True
            waited = said = 0.0
            if waiting:
                self._track_task(asyncio.create_task(self._wake_chime()))
            step = int(WAKE_SAMPLE_RATE * 0.03) * 2
            for at in range(0, len(heard) - step + 1, step):
                ladder.observe(_louder(bytes(heard[at:at + step]), gain), 0.03)
            async for frame in source.frames():
                # Rule 3, mid-session: the mic was handed over free, but she
                # starts speaking (or a PTT press lands) while it is open.
                # Then this session is the second capture: drop it silently.
                # No "released" event either — the half-duplex gate emits its
                # own "muted", and this path must not add a signal.
                if self._wake_capture_busy() is not None:
                    closed_by = "half-duplex"
                    break
                # Audio time, never wall-clock: a stalled stream cannot age a
                # session shut while holding no audio.
                frame_s = len(frame) / float(WAKE_SAMPLE_RATE * 2)
                heard += frame
                asked = ladder.observe(_louder(frame, gain), frame_s)
                if ladder.silent_s == 0.0:
                    spoken = len(heard)
                if waiting:
                    waited += frame_s
                    said = said + frame_s if ladder.silent_s == 0.0 else 0.0
                    waiting = said < 0.3            # longer than her own tone
                    if waited >= WAKE_CALLED_WAIT_S and waiting and not said:
                        closed_by = "nothing asked"
                        break
                    continue
                if (asked or ladder.close_due()
                        or ladder.silent_s >= WAKE_END_SILENCE_S):
                    closed_by = "silence"
                    break
        except asyncio.CancelledError:
            closed_by = "cancelled"
            raise
        except _WakeCeiling:
            closed_by = "ceiling"
        except _WakeStopped:
            closed_by = "stopped"
        except Exception as exc:
            closed_by = "error"
            self._wake_log("wake.listen_error",
                           session_id=str(session_id or ""),
                           error=f"{type(exc).__name__}: {exc}"[:200])
        finally:
            self._wake_listen_source = None
            self._wake_listen_session_id = None
            try:
                # The guard owns the transition AND the zeroing. `endpoint_closed`
                # is the same close dictation uses; it never leaves ATTENDING/
                # LISTENING audio resident.
                self.wake_guard.endpoint_closed()
            except Exception as exc:
                self._wake_log("wake.listen_close_failed",
                               session_id=str(session_id or ""),
                               error=f"{type(exc).__name__}: {exc}"[:200])
            self._wake_log("wake.listen_closed",
                           session_id=str(session_id or ""), reason=closed_by)
            if closed_by == "half-duplex":
                # Rule 3: dropping to the gate that already holds the mic emits
                # nothing new — it is not a transition this session owns.
                pass
            else:
                try:
                    await self._emit_capture_state(
                        "armed" if self.wake_guard.armed else "released",
                        reason=f"wake session closed ({closed_by})")
                except Exception:  # noqa: S110 - capture state is advisory
                    pass
        # Only a request that ended by itself is answered. One cut off at the
        # ceiling was a room talking, not somebody asking.
        if closed_by == "silence":
            try:
                if not await called:
                    self._wake_log("wake.not_called", session_id=str(session_id or ""))
                    return
                await self._wake_answer(
                    str(session_id or ""), bytes(heard), len(session.head),
                    max(spoken, len(session.head)), line)
            except Exception as exc:
                self._wake_log("wake.answer_failed", session_id=str(session_id or ""),
                               error=type(exc).__name__)
            finally:
                self._track_task(asyncio.ensure_future(self._drop_line(line)))

    # -- anyone may call her; only the owner is answered ----------------------
    def _call_listener(self):
        """The call-then-talk listener, or None for the older owner-only wake."""
        hotword = self.config.section("hotword")
        if hotword.get("anyone_can_call") is not True or self.wake_guard.keyword_model is None:
            return None
        from .calling import CallListener
        from .denoise import Denoiser

        cleaner = Denoiser()
        if not cleaner.available:
            print(f"[assistd] calling needs the noise filter: {cleaner.why_not}", flush=True)
            return None
        return CallListener(self.wake_guard.keyword_model, cleaner,
                            threshold=float(hotword.get("call_threshold", 0.7)),
                            window_s=float(hotword.get("keyword_window_s", 1.0)))

    async def _call_feed(self, caller, frame: bytes) -> None:
        busy = self._wake_capture_busy() is not None or (
            self._call_task is not None and not self._call_task.done())
        if busy:
            if caller.listening:
                caller.forget()
                await self._call_over(None)
            return
        if self._talk_drop:
            self._talk_drop = False
            if caller.listening:
                caller.forget()
                await self._call_over("switched off" if self._talk is None else None)
        if caller.listening and not caller.spoke and time.monotonic() > self._call_until:
            # The wait is counted in sound heard; a struggling laptop hears it late.
            caller.forget()
            if self._talk is not None:
                await self._talk_end("quiet")
            await self._call_over("nothing asked")
            return
        if self._talk is not None and not caller.listening:
            if self.wake_guard._guest_door_blocked() or self.wake_guard._in_class_mode():
                self._talk = None
                return
            caller.open(self._talk_left, near=self._talk_near, tone_s=self._talk_tone)
            self._call_until = time.monotonic() + self._talk_left + 3.0
            self._talk_tone = 0.0
            self._call_dial()
            await self._emit_capture_state("open", reason="in conversation")
        if caller.still(frame):
            return
        look = asyncio.ensure_future(asyncio.to_thread(caller.feed, frame))
        waited = caller.waited
        try:
            event = await asyncio.shield(look)
        except asyncio.CancelledError:
            await asyncio.wait({look})          # or it could refill what we drop
            raise
        except Exception as exc:
            self._wake_log("wake.feed_failed", error=type(exc).__name__)
            caller.forget()
            return
        if event == "called":
            guard = self.wake_guard
            if guard._guest_door_blocked() or guard._in_class_mode():
                caller.forget()
                return
            self._wake_log("wake.called")
            self._call_until = time.monotonic() + caller.FIRST_WORD_S + 3.0
            self._track_task(asyncio.create_task(self._wake_chime()))
            self._call_dial()
            await self._emit_capture_state("open", reason="called by name")
        elif event == "nothing":
            if self._talk is not None:
                await self._talk_end("quiet")
            await self._call_over("nothing asked")
        elif event == "asked":
            request, voice = caller.request, caller.voice
            self._talk_left = max(0.0, self._talk_left - waited)
            self._talk_near_now = caller.near
            caller.forget()
            line, self._call_line = self._call_line, None
            early = await self._call_early_over()
            await self._emit_capture_state("armed", reason="request heard")
            self._call_task = self._track_task(asyncio.create_task(
                self._call_answer(request, voice, line, early)))
        elif caller.listening:
            self._call_ahead(caller)
            if self._call_stranger:
                self._call_stranger = False
                caller.forget()
                self._wake_log("wake.other_voice", early=True)
                self._track_task(asyncio.create_task(self._wake_chime(yes=False)))
                await self._call_over("somebody else")

    #: How long a conversation outlives its last word: after a call, and when
    #: it was switched on by hand.
    TALK_S = {"called": 5.0, "button": 120.0}
    #: When she asked something back.
    ANSWER_S = 10.0
    #: An unused transcription line is not kept longer than this.
    LINE_S = 25.0

    def _call_dial(self) -> None:
        """Open the transcriber's line. Nothing is sent on it here."""
        if self._call_line is not None:
            self._track_task(asyncio.ensure_future(self._drop_line(self._call_line)))
        self._call_line = asyncio.ensure_future(self._wake_line(_already()))
        self._call_line_at = time.monotonic()
        self._call_checks, self._call_stranger = 0, False

    async def _talk_end(self, why: str) -> None:
        self._talk = None
        self._wake_log("wake.talk_over", reason=why)
        self._track_task(asyncio.create_task(self._wake_chime(yes=False)))

    async def _talk_switch(self, params: dict) -> dict:
        """The conversation button: on without her name, off at once."""
        self._require_ipc_owner()
        action = str(params.get("action") or "toggle")
        if action not in ("on", "off", "toggle", "status"):
            raise ValueError("talk needs on, off, toggle or status")
        caller = self._caller
        on = self._talk is not None or (caller is not None and caller.listening)
        if action == "status" or action == ("on" if self._talk else "off" if not on else ""):
            return {"talking": on}
        if on and action != "on":
            self._talk_drop = True
            self._talk_offs += 1
            await self._talk_end("switched off")
            return {"talking": False}
        if caller is None or not self.wake_guard.armed:
            raise ValueError("her microphone is off; start it with: assist hotword start")
        if self.wake_guard._guest_door_blocked() or self.wake_guard._in_class_mode():
            raise PermissionError("not during class or show-off mode")
        self._talk_drop = caller.listening
        self._talk, self._talk_left = "button", self.TALK_S["button"]
        self._talk_near, self._talk_tone = 0.0, 0.5
        self._wake_log("wake.talk_on")
        self._track_task(asyncio.create_task(self._wake_chime()))
        return {"talking": True}

    #: Seconds of speech at each try at knowing the voice before they finish.
    #: After the last one it is somebody else talking, and she stops listening.
    CALL_CHECKS = (1, 2, 3, 5)

    def _call_ahead(self, caller) -> None:
        """Start on the words while they talk, if the voice lock already opens."""
        self._judge_ahead(caller)
        if self._call_early is not None:
            self._call_early.add(caller.fresh())
            caller.complete = self._call_early.finished()
            caller.known = caller.complete and self._knows_at_once(self._call_early.so_far)
            return
        if self._call_line is not None and not caller.spoke and (
                time.monotonic() - self._call_line_at > self.LINE_S):
            self._track_task(asyncio.ensure_future(self._drop_line(self._call_line)))
            self._call_line = None
        elif self._call_line is None and caller.spoke:
            self._call_dial()
        check = self._call_check
        if check is not None:
            if not check.done():
                return
            self._call_check = None
            if not check.cancelled() and check.exception() is None and check.result():
                from .early_words import EarlyWords

                self._call_early = EarlyWords(self._call_line)
                self._call_early.add(caller.fresh())
                self._track_task(asyncio.create_task(self._warm_voice()))
                return
            if (self._call_checks >= len(self.CALL_CHECKS) and self._talk is None
                    and not check.cancelled() and check.exception() is None):
                self._call_stranger = True
                return
        if self._call_checks < len(self.CALL_CHECKS):
            voice = caller.early_voice()
            if len(voice) >= self.CALL_CHECKS[self._call_checks] * WAKE_SAMPLE_RATE * 2:
                self._call_checks += 1
                self._call_check = self._track_task(asyncio.create_task(
                    self._voice_passes(voice)))

    _known_words = ("", False)

    def _knows_at_once(self, text: str) -> bool:
        """A whole command as it stands, that more words wouldn't change: act on a shorter pause."""
        if self._known_words[0] != text:
            steps = self.desk.parse(text) or []
            self._known_words = (text, bool(steps) and all(s.kind in (
                "level", "level?", "mute", "media", "inbox", "shut", "close", "app", "screenshot", "reminders", "scheduled") for s in steps))
        return self._known_words[1]

    #: The owner's F2. On again whenever she starts.
    _lock_on = True
    #: The voice being judged in the pause that may end the request, and by what.
    _judged: tuple[bytes, asyncio.Task] | None = None

    def _judge_ahead(self, caller) -> None:
        """The last check takes a quarter of a second: do it before they are waiting."""
        if not self._lock_on or (self._judged is not None and not self._judged[1].done()):
            return
        voice = caller.whole_voice()
        if voice and (self._judged is None or self._judged[0] != voice):
            self._judged = voice, self._track_task(asyncio.create_task(self._voice_passes(voice)))

    async def _whole_passes(self, voice: bytes) -> bool:
        judged, self._judged = self._judged, None
        if judged is not None and judged[0] == voice:
            return await judged[1]
        return await self._voice_passes(voice)

    async def _lock_switch(self, params: dict) -> dict:
        """F2. While she listens, thinks or talks it means nobody called her;
        otherwise it turns the voice lock on or off."""
        self._require_ipc_owner()
        action = str(params.get("action") or "press")
        if action not in ("press", "on", "off", "status"):
            raise ValueError("lock needs press, on, off or status")
        if action == "status":
            return {"locked": self._lock_on, "dismissed": False}
        if action == "press":
            # A press meant for her can land just after she finished, and a second
            # one often follows: neither may touch the lock.
            gone = time.monotonic() - self._left_at < self.JUST_LEFT_S
            if await self._dismiss() or gone:
                self._left_at = time.monotonic()
                return {"locked": self._lock_on, "dismissed": True}
        self._lock_on = not self._lock_on if action == "press" else action == "on"
        self._wake_log("wake.lock", on=self._lock_on)
        self._track_task(asyncio.create_task(self._wake_chime(yes=self._lock_on)))
        from .initiative import notify_lock

        self._track_task(asyncio.create_task(asyncio.to_thread(notify_lock, self._lock_on)))
        return {"locked": self._lock_on, "dismissed": False}

    #: When the last spoken request was taken up, and how long a job it began
    #: still counts as part of the mistake.
    _called_at, JUST_NOW_S = float("-inf"), 30.0
    #: For this long after she goes quiet, F2 is still about her.
    JUST_LEFT_S = 2.5

    async def _dismiss(self) -> bool:
        """It was a mistake: stop listening, thinking and talking. False if she wasn't."""
        caller, answering = self._caller, self._call_task
        listening = self._talk is not None or (caller is not None and caller.listening)
        thinking = answering is not None and not answering.done()
        pressed = self._dictation_task is not None          # Win+N
        if not (listening or thinking or pressed or self.is_speaking() or self._orb_up()):
            return False
        if pressed:
            await self._cancel_dictation({}, cancel_source="cli")
        self._talk_drop = caller is not None and caller.listening
        self._talk_offs += 1
        self._talk = None
        if thinking:
            answering.cancel()
        # What a mistaken call has just set going is a mistake too.
        if time.monotonic() - self._called_at < self.JUST_NOW_S:
            await self.helper.stop(since=self._called_at)
        await asyncio.to_thread(self.speech.interrupt_speech)
        self._set_speaking(False)
        self._wake_log("wake.dismissed")
        # Nothing else would tell the orb: it stayed up "thinking", and the next
        # press switched the lock (2026-12-26).
        await self._emit_capture_state("armed", reason="dismissed")
        self._track_task(asyncio.create_task(self._wake_chime(yes=False)))
        return True

    async def _voice_passes(self, voice: bytes) -> bool:
        if not self._lock_on:
            return True
        # Calling her by name earns some doubt. Joining in on an open conversation
        # doesn't: whoever sits beside the owner is just as near the microphone.
        gate = self.wake_guard.gate
        mark = gate.uncertain if self._talk is None else gate.high
        score = await asyncio.to_thread(self.wake_guard.scorer.score_owner, voice)
        return score is not None and score >= mark

    async def _say_often(self) -> None:
        """Make the lines she says most while nobody is waiting for them."""
        await asyncio.sleep(90)
        for line in SAID_OFTEN:
            while self._calling_now():
                await asyncio.sleep(20)
            try:
                made = await asyncio.to_thread(self.speech.prepare, line)
            except Exception as exc:
                log_event("speech.prepare", level="warn", verdict="stopped",
                          detail=type(exc).__name__)
                return                      # offline or out of quota: next start
            if made:
                await asyncio.sleep(6)      # a trickle, never in a caller's way

    def _calling_now(self) -> bool:
        caller = self._caller
        return bool(self.is_speaking() or (caller is not None and caller.listening))

    async def _warm_voice(self) -> None:
        """Have her voice's line open by the time there is something to say."""
        async def chat() -> None:
            warm = getattr(self.client, "warm_chat", None)
            if warm is not None:
                await warm()

        await asyncio.gather(asyncio.to_thread(self.speech.warm_line), chat(),
                             return_exceptions=True)

    async def _call_early_over(self):
        """Hand over whatever was started early, and stop checking."""
        early, self._call_early = self._call_early, None
        check, self._call_check = self._call_check, None
        if check is not None:
            check.cancel()
        return early

    async def _call_over(self, why: str | None) -> None:
        """Nobody asked for anything: say so in the log and hang up."""
        line, self._call_line = self._call_line, None
        early = await self._call_early_over()
        if early is not None:
            await early.stop()
        if line is not None:
            self._track_task(asyncio.ensure_future(self._drop_line(line)))
        if why:
            self._wake_log("wake.call_over", reason=why)
            await self._emit_capture_state("armed", reason=why)

    async def _call_answer(self, request: bytes, voice: bytes, line, early=None) -> None:
        """The voice lock, on all of it. Until it opens, no audio leaves this laptop.

        `early` holds words from a request whose beginning already passed; the
        whole must pass too before they are acted on.
        """
        session_id = f"wake-{int(time.time() * 1000)}"
        offs = self._talk_offs
        text, known = "", False
        self._words_lost, self._called_at = False, time.monotonic()
        try:
            started = time.monotonic()
            if not await self._whole_passes(voice):
                self._wake_log("wake.other_voice", session_id=session_id)
                if self._talk is None:      # in conversation, others may talk too
                    await self._wake_chime(yes=False)
                return
            confidence, known = None, True
            if early is not None:
                text, confidence = await self._first_words(early, session_id, request)
                if text:
                    self.dictation._ledger_live_session(
                        "gemini_live", len(request) / (WAKE_SAMPLE_RATE * 2), ok=True,
                        error=None)
                else:
                    self._wake_log("wake.early_failed", session_id=session_id)
            else:
                self._track_task(asyncio.create_task(self._warm_voice()))
            if not text and early is None:
                text, confidence = await self._wake_words(session_id, request, line)
            self._wake_log("wake.words", session_id=session_id, early=early is not None,
                           ms=round((time.monotonic() - started) * 1000))
            text = self._strip_self_echo(text).strip()
            self._wake_log("wake.heard", session_id=session_id, chars=len(text))
            if not text and self._words_lost:
                await self._say_words_lost(offs)
            elif not text:
                if self._talk is None:
                    await self._wake_chime(yes=False)
            elif _GOODBYE.match(text) or (_NEVER_MIND.match(text) and not self.desk.expecting()
                                          and self._job_question is None):
                await self._talk_end("goodbye")
            elif self._wake_capture_busy() is None:
                if offs == self._talk_offs:     # not switched off meanwhile
                    self._talk = self._talk or "called"
                    self._talk_left = self.TALK_S[self._talk]
                    self._talk_near = self._talk_near_now
                answer = await self._ask({"text": text, "speak": True, "session_id": session_id,
                                          "voice_confidence": confidence})
                if self._talk == "called":
                    said = str((answer or {}).get("reply") or "").rstrip()
                    if said.endswith("?") or self.desk.expecting():
                        self._talk_left = self.ANSWER_S
                    elif str((answer or {}).get("via") or "") in (DESK_VIA, "local-intent"):
                        self._talk = None           # done as told: nothing to wait for
        except Exception as exc:
            self._wake_log("wake.answer_failed", session_id=session_id,
                           error=type(exc).__name__)
            if known and not text:
                await self._say_words_lost(offs)
            else:
                await self._wake_chime(yes=False)
        finally:
            if early is not None:
                await early.stop()
            if line is not None:
                await self._drop_line(line)
            if not self.is_speaking():
                await self._emit_live_capture_state(reason="answered")

    #: How long the early words may lag before the whole recording is sent too.
    SECOND_TRY_S = 1.2

    async def _first_words(self, early, session_id: str,
                           request: bytes) -> tuple[str, float | None]:
        """The early words, or a second try's, whichever is there first."""
        first = asyncio.create_task(early.words())
        second = here = None
        try:
            done, _ = await asyncio.wait({first}, timeout=self.SECOND_TRY_S)
            if done and first.exception() is None and first.result():
                return first.result(), None
            self._wake_log("wake.early_late", session_id=session_id)
            second = asyncio.create_task(
                self._wake_words(session_id, request, None, last_resort=False))
            here = asyncio.create_task(self._heard_here(request))
            left = {second, here} if done else {first, second, here}
            while left:
                done, left = await asyncio.wait(left, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is not None:
                        continue
                    text, confidence = task.result() if task is second else (task.result(), None)
                    if text:
                        self._words_lost = False
                        return text, confidence
            return "", None
        finally:
            tries = [t for t in (first, second, here) if t is not None]
            for task in tries:
                task.cancel()
            await asyncio.gather(*tries, return_exceptions=True)

    #: Harmless if this laptop's small recogniser got a word wrong. Closing an app isn't.
    _LOCAL_WORDS = frozenset({"level", "level?", "mute", "media", "inbox", "app", "screenshot",
                              "reminders", "scheduled"})

    async def _heard_here(self, request: bytes) -> str:
        """The words by this laptop alone, for when the line is slow. "" unless
        they are, word for word, a simple command: it mishears too much for more."""
        text = (await asyncio.to_thread(self.speech.listener.hear, request, WAKE_SAMPLE_RATE) or "").strip()
        steps = self.desk.parse(text) if text else None
        if (steps and all(s.kind in self._LOCAL_WORDS for s in steps)) or tube.wanted(text) is not None:
            self._wake_log("wake.heard_here")
            return text
        return ""

    async def _say_words_lost(self, offs: int) -> None:
        """It was the owner and the line failed: say so, and stay for another try."""
        if self._wake_capture_busy() is not None:
            return
        if offs == self._talk_offs:
            self._talk = self._talk or "called"
            self._talk_left, self._talk_near = self.ANSWER_S, self._talk_near_now
        await self._speak_in_background(LOST_WORDS)

    async def _wake_chime(self, *, yes: bool = True) -> None:
        """"Yes?" as a short rising tone, "no" as a falling one."""
        player = shutil.which("pw-play")
        if player is None:
            return
        rate = 24000
        pcm = array.array("h", (
            int(2600 * math.sin(math.pi * i / (rate * 0.16)) * math.sin(
                2 * math.pi * (660 if i < rate * 0.08 else 880 if yes else 440)
                * i / rate))
            for i in range(int(rate * 0.16)))).tobytes()
        with tempfile.TemporaryDirectory(prefix="elaria-tone-") as folder:
            path = Path(folder) / "tone.wav"
            with wave.open(str(path), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(rate)
                out.writeframes(pcm)
            with contextlib.suppress(Exception):
                process = await asyncio.create_subprocess_exec(
                    player, str(path), stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(process.wait(), 3.0)

    async def _wake_line(self, called):
        """Open the transcriber while they talk, once her name was heard.

        Nothing is sent on it here: the words wait for the checks at the end.
        """
        if not await asyncio.shield(asyncio.ensure_future(called)):
            return None
        connectivity = self.dictation._connectivity()
        if connectivity and connectivity.is_offline:
            return None
        from . import asr

        live = asr.make_live_transport(self.config)
        try:
            await asyncio.wait_for(live.connect(), 4.0)
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(live.close(), 0.5)
            raise
        return live

    @staticmethod
    async def _drop_line(line) -> None:
        """Close a line nobody took. One that was used is already closed."""
        if not line.done():
            line.cancel()
        live = (await asyncio.gather(line, return_exceptions=True))[0]
        if live is not None and not isinstance(live, BaseException):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(live.close(), 0.5)

    def _owner_voice(self, load_reference) -> list[float] | None:
        """The enrolled voiceprint, if the speaker model in use made it."""
        from .voiceprint import ENROLL_MODEL, _parse_onnx_target

        hotword = self.config.section("hotword")
        pinned, _ = _parse_onnx_target(str(hotword.get("ecapa_cmd") or "").strip(), None)
        return load_reference(hotword.get("ecapa_reference"),
                              model=ENROLL_MODEL if pinned else None)

    async def _wake_answer(self, session_id: str, pcm: bytes, head: int,
                           spoken: int, line=None) -> None:
        """Turn a verified spoken request into words and answer it aloud."""
        tail = pcm[head:spoken]
        if len(tail) >= WAKE_SAMPLE_RATE * 2 * 2:
            # The opening was checked. Two more seconds of speech is enough to
            # notice that somebody else took over.
            score = await asyncio.to_thread(self.wake_guard.scorer.score_owner, tail)
            if score is None or score < self.wake_guard.gate.uncertain:
                self._wake_log("wake.other_voice", session_id=session_id)
                return
        text, confidence = await self._wake_words(session_id, pcm, line)
        text = self._strip_self_echo(text).strip()
        self._wake_log("wake.heard", session_id=session_id, chars=len(text))
        if not text or self._wake_capture_busy() is not None:
            return
        await self._ask({"text": text, "speak": True, "session_id": session_id,
                         "voice_confidence": confidence})

    def _wake_called(self, pcm: bytes) -> bool:
        """Was her name said? Heard on this laptop; no audio leaves before a yes."""
        from .hotword import called_by_name

        return called_by_name(self.speech.listener.hear(pcm, WAKE_SAMPLE_RATE) or "")

    async def _wake_words(self, session_id: str, pcm: bytes, line=None, *,
                          last_resort: bool = True) -> tuple[str, float | None]:
        """The fast live route, then this laptop (or batch) if that fails."""
        connectivity = self.dictation._connectivity()
        if not (connectivity and connectivity.is_offline):
            started, text, problem = time.monotonic(), "", None
            try:
                live = None
                if line is not None:
                    live = (await asyncio.gather(asyncio.shield(line),
                                                 return_exceptions=True))[0]
                ready = live is not None and not isinstance(live, BaseException)
                text = await (live_transcript(self.config, pcm, transport=live, connected=True)
                              if ready else live_transcript(self.config, pcm))
            except Exception as exc:
                problem = type(exc).__name__
                self._words_lost = True
                self._wake_log("wake.live_failed", session_id=session_id, error=problem)
            self.dictation._ledger_live_session(
                "gemini_live", len(pcm) / (WAKE_SAMPLE_RATE * 2), ok=bool(text),
                error=problem)
            self._wake_log("wake.live", session_id=session_id,
                           ms=round((time.monotonic() - started) * 1000))
            if text or not last_resort:
                return text, None
        return await asyncio.to_thread(self._wake_transcribe, session_id, pcm)

    def _wake_transcribe(self, session_id: str, pcm: bytes) -> tuple[str, float | None]:
        """Same recogniser as push-to-talk; the recording is deleted after."""
        from .asr import transcribe_dictation

        with tempfile.TemporaryDirectory(prefix="elaria-wake-") as folder:
            path = capture_mod.write_wav(Path(folder) / "request.wav", [pcm])
            connectivity = self.dictation._connectivity()
            outcome = transcribe_dictation(
                self.config, self.dictation.client, str(path),
                offline=bool(connectivity and connectivity.is_offline),
                local_backend=self.dictation.local_backend, session_id=session_id)
        return outcome.text or "", outcome.confidence

    def _wake_log(self, event: str, **fields) -> None:
        """Metadata-only lifecycle marker — never audio, never a score."""
        try:
            self.store.log_persona_event(
                iso_now(), event, json.dumps(fields, sort_keys=True))
        except Exception:
            return

    _mic_gain = 1.0

    async def _mic_level_loop(self, target: str) -> None:
        """Other apps turn the microphone down (0.87 to 0.46 in a day). Rather than
        fight them over it, she makes up for it in what she hears."""
        from .desk import run_command

        while target:
            code, out = await asyncio.to_thread(run_command, ["pactl", "get-source-volume", target])
            found = re.search(r"(\d+)%", out) if code == 0 else None
            gain = makeup(int(found[1]) / 100 if found else None)
            if abs(gain - self._mic_gain) > 0.05:
                log_event("mic.level", verdict="made up" if gain > 1 else "fine", detail=f"gain={gain:.2f}")
            self._mic_gain = gain
            await asyncio.sleep(20)

    async def _hotword_loop(self) -> None:
        """Feed always-on frames through the guard + watchdog.

        Stall semantics: no frames for `stall_timeout_s` disarms, zeroes both
        RAM buffers and leaves a visible "stalled" state. Never a silent
        forever-recording.

        Round Z: the loop no longer discards `feed()`'s return value. On the
        frame that closes a VERIFIED command window the guard answers
        ATTENDING, `_wake_listen_after_feed` opens the one bounded session,
        and every following frame is yielded into it. No second capture is
        ever opened.
        """
        guard = self.wake_guard
        source = None
        await self._emit_capture_state("armed")
        try:
            source = self._hotword_capture_factory()
        except Exception as exc:
            # Capture cannot open on this box — the hotword path is dark.
            guard.disarm(reason="error")
            await self.broadcast({"event": "hotword.stalled",
                                  "state": "stalled", "error": str(exc)[:200]})
            await self._emit_capture_state("unavailable",
                                           reason=f"hotword capture unavailable: {exc}"[:256])
            return
        self._caller = caller = await asyncio.to_thread(self._call_listener)
        self._mic_gain = 1.0
        level = (self._track_task(asyncio.create_task(self._mic_level_loop(str(getattr(source, "target", "") or ""))))
                 if caller is not None else None)
        try:
            async for frame in source.frames():
                if not guard.armed:
                    break
                if caller is not None:
                    guard.note_frame(frame)
                    await self._call_feed(caller, louder(frame, self._mic_gain))
                elif self._wake_listen_source is not None:
                    # A verified session owns the mic: its frames go there and
                    # the always-on guard stays out of the way until it closes.
                    # The ring/watchdog still see every frame — a stalled
                    # capture must be able to end the session it is feeding.
                    guard.note_frame(frame)
                    self._wake_listen_feed(frame)
                    # After a hiccup the microphone delivers a burst without
                    # pausing; without this the reader never gets a turn.
                    await asyncio.sleep(0)
                    if guard.watchdog.check():
                        self._wake_listen_abort("stalled")
                        # The blocker below owns the disarm + the ONE stall
                        # announcement; the session closer emits its own state.
                        self._wake_listen_session_stalled = True
                else:
                    # On a thread: checking a voice takes half a second, and
                    # nothing else in the daemon should wait for it.
                    look = asyncio.ensure_future(
                        asyncio.to_thread(guard.feed, frame))
                    try:
                        result = await asyncio.shield(look)
                    except asyncio.CancelledError:
                        # Let it finish, or it could hold audio after `disarm`.
                        await asyncio.wait({look})
                        raise
                    except Exception as exc:
                        # Rule 1: an exception means NO session. The always-on
                        # path survives it; nothing is opened from a failure.
                        self._wake_log("wake.feed_failed",
                                       error=f"{type(exc).__name__}: {exc}"[:200])
                        result = None
                    await self._wake_listen_after_feed(result)
                if guard.watchdog.check():
                    guard.disarm(reason="stalled")
                    if self._wake_listen_session_stalled:
                        # The session's closer already said "stalled"; do not
                        # announce the same stall twice for one frame.
                        self._wake_listen_session_stalled = False
                    else:
                        await self.broadcast({"event": "hotword.stalled",
                                              "state": "stalled"})
                    await self._emit_capture_state("stalled", reason="stalled")
                    break
            # BH-K7: the stream ending underneath an armed guard IS the
            # stall (PipeWireCapture ends frames() at its stall deadline).
            # The old loop just fell out, leaving status claiming "armed"
            # over a dead capture — and its finally called a sync close()
            # PipeWireCapture does not have, leaking the pw-record process.
            if guard.armed:
                guard.disarm(reason="stalled")
                await self.broadcast({"event": "hotword.stalled",
                                      "state": "stalled"})
                await self._emit_capture_state("stalled", reason="stalled")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            guard.disarm(reason="error")
            await self.broadcast({"event": "hotword.stalled",
                                  "state": "stalled", "error": str(exc)[:200]})
            await self._emit_capture_state("stalled", reason="error")
        finally:
            if level is not None:
                level.cancel()
            # Round Z: the stream ending underneath a wake session is the
            # same stall, one level up — the session must not sit on a queue
            # nothing is filling. Its own closer emits the state.
            if self._wake_listen_source is not None:
                self._wake_listen_abort("hotword capture ended")
            self._caller = self._talk = None
            if caller is not None:
                caller.forget()
            if source is not None:
                aclose = getattr(source, "aclose", None)
                if callable(aclose):
                    # Shielded: hotword.stop cancels this task, and the
                    # capture must still be reaped (K6 escalates inside).
                    close_task = asyncio.ensure_future(aclose())
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(close_task), timeout=3.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(f"[assistd] hotword capture close failed: "
                              f"{type(exc).__name__}: {exc}", flush=True)
                else:
                    close = getattr(source, "close", None)
                    if callable(close):
                        close()

    async def _hotword_start(self, params: dict) -> dict:
        from .wake_guard import KeywordModelUnavailable

        unsafe = bool(params.get("unsafe_energy_test"))
        from .voiceprint import load_reference
        if hasattr(self.wake_guard.scorer, "reference"):
            self.wake_guard.scorer.reference = self._owner_voice(load_reference)
        self._hotword_wanted = self.config.section("hotword").get("autostart") is True
        try:
            status = self.wake_guard.arm(unsafe_energy_test=unsafe)
        except KeywordModelUnavailable as exc:
            # The wake path cannot open — the console must learn that, not a calm idle.
            await self._emit_capture_state("unavailable",
                                           reason=f"wake path unavailable: {exc}"[:256])
            raise ValueError(str(exc)) from exc
        if not unsafe:
            # Loading takes seconds; do it now, not in the first request.
            self._track_task(asyncio.create_task(
                asyncio.to_thread(self._wake_called, bytes(WAKE_SAMPLE_RATE))))
        if self._hotword_task is None or self._hotword_task.done():
            self._hotword_task = asyncio.create_task(self._hotword_loop())
        return {"hotword": status,
                "note": ("UNSAFE ENERGY TEST — plumbing only; this trigger "
                         "can never open command listening"
                         if unsafe else "armed with the real keyword model")}

    async def _hotword_autostart(self) -> None:
        """Keep listening from login, and again after a sleep stalls the mic."""
        said = None
        while True:
            if (self._hotword_wanted
                    and (self._hotword_task is None or self._hotword_task.done())):
                try:
                    await self._hotword_start({})
                    said = None
                except ValueError as exc:
                    if str(exc) != said:
                        said = str(exc)
                        print(f"[assistd] wake word off: {said}", flush=True)
            await asyncio.sleep(10)

    async def _hotword_stop(self, params: dict) -> dict:
        self._hotword_wanted = False
        task = self._hotword_task
        self._hotword_task = None
        # Round Z: a wake session never outlives the path that feeds it. Its
        # own closer (`_wake_listen_session`'s finally) emits the state and
        # zeroes the guard's buffers, so `disarm` below cannot resurrect one.
        if self._wake_listen_task is not None and not self._wake_listen_task.done():
            self._wake_listen_abort("hotword stopped")
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        listen, self._wake_listen_task = self._wake_listen_task, None
        if listen is not None and not listen.done():
            listen.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await listen
        await self._emit_capture_state("released", reason="hotword stopped")
        return {"hotword": self.wake_guard.disarm(reason="manual")}

    async def _hotword_status(self, params: dict) -> dict:
        return {"hotword": self.wake_guard.status()}

    async def _hotword_purge(self, params: dict) -> dict:
        removed = self.wake_guard.clips.purge()
        return {"purged": removed}

    async def _class_status(self, params: dict) -> dict:
        return {"class_mode": self.presence.status().as_dict()}

    async def _class_set(self, params: dict) -> dict:
        if "enabled" in params:
            raw_enabled = params["enabled"]
            enabled = (
                raw_enabled.strip().lower() in ("1", "true", "yes", "on")
                if isinstance(raw_enabled, str)
                else bool(raw_enabled)
            )
            status = self.presence.set_enabled(enabled)
        elif str(params.get("action") or "").lower() == "toggle":
            status = self.presence.toggle()
        else:
            raise ValueError("class.set needs params.enabled (bool) or action=toggle")
        await self.broadcast({"event": "class.changed",
                              "class_mode": status.as_dict()})
        return {"class_mode": status.as_dict(), "enabled": status.enabled}

    async def _class_toggle(self, params: dict) -> dict:
        status = self.presence.toggle()
        await self.broadcast({"event": "class.changed",
                              "class_mode": status.as_dict()})
        return {"class_mode": status.as_dict()}

    async def _speech_status(self, params: dict) -> dict:
        return {"voice": self.speech.status()}

    async def _speech_models(self, params: dict) -> dict:
        """`assist voice models`: the real list, never a remembered model name."""
        return await asyncio.to_thread(self.client.list_models)

    async def _speech_say(self, params: dict) -> dict:
        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("speech.say needs params.text")
        play = bool(params.get("play", True))
        worker = self._start_speech_task(text, play=play)
        result = await (asyncio.shield(worker) if play else worker)
        return {"speech": result.as_dict()}

    async def _speech_warm(self, params: dict) -> dict:
        """`speech.warm`: an explicit warm cycle (also `assist voice warm`).

        Opening the ack gate here is what makes `assist voice warm` the documented
        cure for a cold cache: from now on the hot path is allowed to answer.
        """
        warmed = await asyncio.to_thread(self.speech.warm_ack_cache)
        if self.speech.ack_cache_state()["complete"]:
            self._ack_cache_ready.set()
        return {"warmed": warmed, "voice": self.speech.status()}

    async def _speech_audition(self, params: dict) -> dict:
        manifest = await asyncio.to_thread(
            self.speech.generate_auditions, params.get("text"))
        return {"audition": manifest}

    async def _speech_select(self, params: dict) -> dict:
        candidate = self.speech.select_voice(str(params.get("candidate") or ""))
        return {"selected": candidate.as_dict(), "voice": self.speech.status()}

    async def _queue_list(self, params: dict) -> dict:
        return {"jobs": self.cloud_queue.list_jobs(params.get("status"),
                                                  int(params.get("limit", 100))),
                "counts": self.store.cloud_job_counts()}

    async def _queue_drain(self, params: dict) -> dict:
        return await self._drain_queue_and_announce()

    async def _queue_approve(self, params: dict) -> dict:
        job = self.cloud_queue.approve(_int_param(params, "job_id"))
        return {"job": job, "note": "approved; run queue.drain to process it"}

    async def _queue_enqueue_external(self, params: dict) -> dict:
        job_id = self.cloud_queue.enqueue_external(
            str(params.get("action") or "external"),
            str(params.get("description") or ""),
            dict(params.get("payload") or {}))
        return {"job_id": job_id, "status": "awaiting_approval"}

    @property
    def _ptt_processing(self) -> bool:
        """True while any released session still has its finisher in flight.

        Derived (BUG 6d) so a superseded session's late finish can never
        clear — or fail to clear — another session's processing state.
        """
        return bool(self._ptt_finishing)

    def _ptt_log(self, step: str, **fields) -> None:
        """BUG 6c instrumentation: ptt.start -> session create -> capture spawn.

        Each step is a persona event so the next hardware run shows exactly
        where it stops — "capture_target" in status alone is not enough when
        last_capture stays null and the journal has no capture/dictate lines.
        """
        try:
            self.store.log_persona_event(
                iso_now(), "ptt.lifecycle", json.dumps({"step": step, **fields}))
        except Exception:
            return

    def _dictate_log(self, step: str, **fields) -> None:
        """Lifecycle markers for work after the dictation task returns."""
        try:
            self.store.log_persona_event(
                iso_now(), "dictate.lifecycle", json.dumps({"step": step, **fields}))
        except Exception:
            return

    # -- WP0 watchdog (§4.2): the 5-minute session ceiling -------------------
    def _session_ceiling_s(self) -> float:
        try:
            return float(self.config.section("transcribe").get(
                "ptt_session_ceiling_s",
                DEFAULTS["transcribe"]["ptt_session_ceiling_s"]))
        except (TypeError, ValueError):
            return float(DEFAULTS["transcribe"]["ptt_session_ceiling_s"])

    def _session_holders(self) -> list[dict]:
        """Every session currently holding a mic / a Live slot (§4.2).

        The free tier allows 3 concurrent Live sessions; this is the honest
        enumeration `assist status` and the ladder's wake chain read. A row
        exists exactly while a holder exists — no caching, no guessing.
        """
        holders: list[dict] = []
        now = time.monotonic()
        sid = self._ptt_session_id
        if sid is not None and (self._dictation_task is not None
                                or sid in self._ptt_finishing):
            age = (round(now - self._ptt_started_at, 1)
                   if self._ptt_started_at is not None else None)
            holders.append({
                "kind": "ptt" if self._dictation_task is not None else "ptt-finishing",
                "session_id": sid,
                "age_s": age,
                "live": True,
                "capture_target": self._ptt_capture_target,
            })
        meeting = self._meeting
        if meeting is not None:
            started = meeting.get("started_mono")
            holders.append({
                "kind": "meeting",
                "session_id": meeting.get("session_id"),
                "age_s": (round(now - started, 1)
                          if isinstance(started, (int, float)) else None),
                "live": False,
            })
        try:
            state = getattr(self.event_service, "_state", None)
            if isinstance(state, dict) and state.get("status") == "running":
                holders.append({
                    "kind": "event",
                    "session_id": state.get("session_id") or state.get("event_id"),
                    "age_s": None,
                    "live": False,
                })
        except Exception:  # noqa: S110 - a broken read is one fewer holder row
            pass
        return holders

    async def _watchdog_tick(self, *, now: float | None = None) -> bool:
        """Auto-close a PTT/live session past the ceiling. True iff closed.

        The close is the graceful release path (finisher, terminal result,
        broadcasts) — never a hard cancel — and it leaves a visible marker in
        three places: the stdout schema line, the store's journal, and
        `assist status` (`last_watchdog_close`). The recording is kept by the
        session itself and its path lands in the session's own close line.
        """
        ceiling = self._session_ceiling_s()
        sid = self._ptt_session_id
        if (sid is None or self._ptt_started_at is None
                or self._ptt_released_at is not None
                or sid in self._ptt_finishing
                or self._dictation_task is None or self._dictation_task.done()):
            return False
        age = (now if now is not None else time.monotonic()) - self._ptt_started_at
        if age < ceiling:
            return False
        marker = {
            "session_id": sid,
            "age_s": round(age, 1),
            "ceiling_s": ceiling,
            "capture_target": self._ptt_capture_target,
            "message": (f"watchdog closed session {sid} after "
                        f"{round(age, 1)} s — the mic was still held past the "
                        f"{ceiling:g} s ceiling; the recording is kept"),
        }
        try:
            self.store.log_persona_event(
                iso_now(), "watchdog.close", json.dumps(marker))
        except Exception:  # noqa: S110 - the schema line below is the marker
            pass
        log_event("watchdog.close", level="warn", session_id=sid,
                  verdict="closed", detail=marker["message"])
        self._last_watchdog_close = {**marker, "ts": iso_now()}
        try:
            await self._ptt_stop({"wait_s": 0, "watchdog": True})
        except Exception as exc:
            self._ptt_log("ptt.watchdog_close_failed", session_id=sid,
                          error=f"{type(exc).__name__}: {exc}"[:200])
        return True

    async def _session_watchdog_loop(self) -> None:
        """Periodic ceiling sweep. Cheap when nothing is holding."""
        while True:
            await asyncio.sleep(15.0)
            try:
                await self._watchdog_tick()
            except Exception as exc:      # never die: the watchdog is a sensor
                print(f"[assistd] session watchdog tick failed: {exc}", flush=True)

    @staticmethod
    def _consume_task_result(task: asyncio.Future) -> None:
        if task.cancelled():
            return
        try:
            task.exception()
        except BaseException:
            return

    async def _await_dictate_step(self, step: str, awaitable, *,
                                  session_id: str | None,
                                  timeout_s: float):
        """Bound and journal post-dictation daemon work."""
        timeout_s = max(0.0, float(timeout_s))
        started = time.monotonic()
        self._dictate_log(f"{step}_start", session_id=str(session_id or ""),
                          timeout_s=timeout_s)
        task = asyncio.ensure_future(awaitable)
        try:
            done, _pending = await asyncio.wait(
                {task}, timeout=timeout_s,
                return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                task.add_done_callback(self._consume_task_result)
            self._dictate_log(f"{step}_cancelled",
                              session_id=str(session_id or ""),
                              elapsed_s=round(time.monotonic() - started, 3))
            raise
        if not done:
            task.cancel()
            task.add_done_callback(self._consume_task_result)
            self._dictate_log(
                f"{step}_timeout", session_id=str(session_id or ""),
                timeout_s=timeout_s,
                elapsed_s=round(time.monotonic() - started, 3))
            raise TimeoutError(f"{step} timed out after {timeout_s:.1f}s")
        try:
            result = task.result()
        except Exception as exc:
            self._dictate_log(
                f"{step}_failed", session_id=str(session_id or ""),
                elapsed_s=round(time.monotonic() - started, 3),
                error=f"{type(exc).__name__}: {exc}"[:200])
            raise
        self._dictate_log(f"{step}_done", session_id=str(session_id or ""),
                          elapsed_s=round(time.monotonic() - started, 3))
        return result

    async def _ptt_start(self, params: dict) -> dict:
        # §18: ack RETURNS immediately; capture + Live session spin up in a
        # background task behind it. The user is already talking while the
        # socket opens — parse-while-you-speak starts here (§18 rule 3).
        self._ptt_log("ptt.start.received", params={k: str(v)[:80] for k, v in params.items()})
        if self._dictation_task and not self._dictation_task.done():
            # VB-11: the loser of the race is refused, and a refusal is not a
            # request to be acknowledged. She is already listening; a second
            # cue or sentence is two voice events for one press. No ack plays.
            route = self.speech.route("")
            self._ptt_log("ptt.start.refused_already_listening")
            return {"listening": True, "already_listening": True, "ack": None,
                    "speech": {**route, "ack_kind": SESSION_CUE_KIND,
                               "cue": True, "audio_path": None,
                               "cached": False, "played": False,
                               "suppressed": "already listening — no second ack"},
                    "note": "already listening"}
        # F17, before any sound: a deployment that cannot name the node it is
        # configured to record does not get an earcon promising a listener.
        wants_device = (str(params.get("source")
                            or self.config.section("capture").get("source", "mic")
                            or "mic").lower()
                        != "simulated") and (
            os.environ.get("ASSIST_CAPTURE", "").strip().lower()
            not in ("simulated", "mock", "fake"))
        if wants_device:
            try:
                self.audio.resolve_target(params.get("target"))
            except GatewayRefused as exc:
                self._ptt_log("ptt.start.refused_policy", reason=str(exc)[:200])
                return {"listening": False, "refused": str(exc),
                        "gateway": self.audio.status(),
                        "note": "no earcon played — the session never started"}
        # Session open is a neutral earcon, never a full spoken sentence.
        ack = await self._ack({"kind": SESSION_CUE_KIND})
        self._ptt_log("ptt.start.ack_done")
        capture_cfg = self.config.section("capture")
        frame_ms = int(capture_cfg.get("chunk_ms", 30))
        source_kind = params.get("source") or capture_cfg.get("source", "mic")
        # Test-hermeticity seam (owner order 2026-10-26): bug6-class tests
        # must never open the real mic — the CLI-subprocess dictate test
        # captured ~0 s of room audio on the laptop and reported "no speech
        # captured" where the scripted mock transcript was expected. An
        # env-forced simulated capture fixes it for in-process daemons and
        # spawned CLIs alike.
        if os.environ.get("ASSIST_CAPTURE", "").strip().lower() in (
                "simulated", "mock", "fake"):
            source_kind = "simulated"
        # BUG 6 (2026-10-20): dictate used to spawn pw-record with NO --target
        # (params["target"] was never set by `assist dictate`) while the owner's
        # working microphone sat in config. Resolution order: explicit param →
        # [capture] mic_target → [meeting] mic_target → default source. The
        # resolved node is reported and logged — never a mystery capture.
        target = (params.get("target")
                  or capture_cfg.get("mic_target")
                  or self.config.section("meeting").get("mic_target")
                  or None)
        stall_timeout_s = float(capture_cfg.get("stall_timeout_s", 8.0))
        self._ptt_log("ptt.start.target_resolved", target=str(target or "default"), source_kind=str(source_kind))
        # F28: arbitration lives in the gateway, and a refusal is an ANSWER —
        # no ack, no session, one clear line.
        arbitration = self.audio.request_ptt()
        if not arbitration.allowed:
            self._ptt_log("ptt.start.refused_arbitration", reason=arbitration.reason)
            return {"listening": False, "refused": arbitration.reason,
                    "gateway": arbitration.as_dict(),
                    "note": "the microphone has one owner; nothing started"}
        simulated = False
        try:
            opened = self.audio.open_capture(
                params={"target": target},
                source_kind=("simulated" if source_kind == "simulated" else "mic"),
                frame_ms=frame_ms, stall_timeout_s=stall_timeout_s)
            self._capture_source = opened["source"]
            simulated = bool(opened["simulated"])
            self._ptt_log("ptt.start.capture_spawn", target=opened["target"],
                          simulated=simulated,
                          kind=type(self._capture_source).__name__,
                          node_policy=opened["node_policy"],
                          # BUG-HW1: the exact argv, journaled at capture
                          # start so the next hardware report is self-diagnosing.
                          argv=getattr(self._capture_source, "argv", None))
        except GatewayRefused as exc:
            if getattr(exc, "refusal", "device") == "policy":
                # A policy refusal is an ANSWER, never a silent simulation.
                self.audio.end_ptt()
                self._ptt_log("ptt.start.refused_policy", reason=str(exc)[:200])
                await self._emit_capture_state("unavailable",
                                               reason=f"capture refused: {exc}"[:256])
                return {"listening": False, "refused": str(exc),
                        "gateway": self.audio.status(),
                        "note": "nothing captured — the node is not configured"}
            # A device refusal is not a fallback to the system default either:
            # with no PipeWire here the pipeline is exercised on simulated
            # frames and the receipt says exactly that.
            opened = self.audio.open_capture(source_kind="simulated",
                                             frame_ms=frame_ms)
            self._capture_source = opened["source"]
            simulated = True
            self._ptt_log("ptt.start.capture_spawn_fallback",
                          target=str(target or "unconfigured"),
                          reason=str(exc)[:160], kind="SimulatedCapture")
        self.audio.begin_ptt()
        self._stop_event = asyncio.Event()
        # J4/F30: Escape is a different signal from release, and it must reach
        # the session that is already capturing.
        self._cancel_event = asyncio.Event()
        self._dictation_session_mode = str(params.get("mode") or "narration")
        self.mode = "listening"
        self._ptt_log("ptt.start.mode_listening", mode=self.mode)
        # Hotkey path: use the monitor's latest snapshot, never probe here.
        connectivity = await self._connectivity_snapshot(refresh=False)
        await self.broadcast({"event": "status.changed", "mode": self.mode,
                              "connectivity": connectivity.as_dict()})

        async def dictation_sink(event: dict) -> None:
            # Cached audio only: the soft check-in must never wait on TTS.
            # SILENCE HOTFIX: the check-in itself is now gated at the source
            # (transcribe.py) — it can only arrive after a real utterance
            # landed, so a silent session never queues this playback at all.
            if event.get("event") == "session.checkin" and self.speech.cached_ack("checkin"):
                self._queue_ack_playback("checkin")
            if event.get("event") == "session.ended" and event.get("capture"):
                # J5: both peaks and the dropout count, kept for doctor.
                self._last_capture_diag = dict(event["capture"])
            if event.get("event") == "session.silent_close":
                # Rule 1: carry the plain line to console status live — a
                # session that closed itself must not wait for a release.
                self._last_session_line = str(event.get("message") or HEARD_NOTHING)
            await self.broadcast(event)

        # BUG5: wrap source to mute while speaking. BUG6: the Live transport
        # gets the same playback probe so its own uplink gate agrees with the
        # daemon's half-duplex state, instead of relying on the wrapper alone.
        muted_source = self._wrap_muted(self._capture_source)
        # J4: the session reads the cancel event off the service, the same way
        # it has always read the stop event from this call site.
        try:
            self.dictation.cancel_event = self._cancel_event
        except Exception as exc:
            # A dictation double that refuses attributes simply cannot be
            # cancelled; the session still stops on release. Logged, never
            # silent, because a cancel that cannot reach the session is a
            # capability gap the owner should be able to see.
            self._ptt_log("ptt.start.cancel_unavailable",
                          error=f"{type(exc).__name__}: {exc}"[:200])
        session_id = uuid.uuid4().hex[:12]
        old_session_id = self._ptt_session_id
        self._ptt_session_id = session_id
        self._ptt_last_session_id = session_id
        self._ptt_last_result = None
        self._ptt_results.pop(session_id, None)
        self._ptt_result_events.pop(session_id, None)
        self._ptt_finishing.discard(session_id)
        self._ptt_started_at = time.monotonic()
        self._ptt_released_at = None
        # G.7.4 (2026-10-27): per-session transients must not outlive their
        # session (third-party bug class: a crashed session's flags carried
        # over until restart). The G.6 stage tables are keyed by session id
        # — keep the last few (a reply still playing owes its table) and
        # prune everything older, so a crash cannot accumulate them forever.
        for _sid in list(self._stage_marks)[:-4]:
            self._stage_marks.pop(_sid, None)
        if len(self._latency_emitted) > 16:
            self._latency_emitted = set(list(self._latency_emitted)[-8:])
        self._ptt_capture_target = str(getattr(self._capture_source, "target", None) or "default")
        # BUG 6d: a session replaced before it produced a result is TERMINAL.
        # Mark it now — "superseded, finished without a result" — so any
        # ptt.result waiter on the old id resolves at once instead of parking
        # on an event only a matching session id would ever set. A session
        # that is still finishing keeps its real result coming (its finisher
        # resolves its own waiters unconditionally).
        if (old_session_id is not None and old_session_id != session_id
                and old_session_id not in self._ptt_finishing
                and old_session_id not in self._ptt_results):
            self._ptt_log("ptt.start.superseded_without_result",
                          session_id=session_id,
                          superseded_session_id=old_session_id)
            self._ptt_mark_terminal(
                old_session_id,
                self._ptt_unfinished_payload(old_session_id,
                                             superseded_by=session_id))
        self._ptt_log("ptt.start.session_create", session_id=session_id, capture_target=self._ptt_capture_target, mode=self._dictation_session_mode)
        # §4.8 schema line: session.open — the live sensor for "is a session
        # holding the mic right now" (the ladder's wake chain reads these).
        log_event("session.open", session_id=session_id, verdict="listening",
                  detail=(f"{self._dictation_session_mode} session open — "
                          f"capture target {self._ptt_capture_target}"))
        try:
            def early_dispatch(text: str) -> None:
                # M-4: the leg landed — hand the text to the gate NOW; the
                # turn's tail work (cleanup, persist) continues after.
                self._early_dispatch_reply(session_id, text, params)

            self._dictation_task = self._track_task(asyncio.create_task(
                self.dictation.dictate(
                    muted_source, mode=self._dictation_session_mode,
                    sink=dictation_sink, stop_event=self._stop_event,
                    is_playback_active=self.is_speaking,
                    session_id=session_id,
                    on_final_text=early_dispatch)))
            self._ptt_log("ptt.start.dictate_spawned", session_id=session_id)
            # Stream H.4 (2026-10-27): the owner sees the mic in-use
            # indicator linger after a session ("takes a minute to …
            # stop"). Privacy-adjacent: probe the capture node's
            # PipeWire state ~5s after the dictation task ends and log
            # `capture.node_state`. Best-effort and bounded — no
            # PipeWire on this box means one honest "probe unavailable".
            self._spawn_probe(asyncio.create_task(self._mic_release_probe(
                session_id, self._dictation_task,
                str(getattr(self._capture_source, "target", None) or ""))))
        except Exception as exc:
            self._ptt_log("ptt.start.dictate_spawn_failed", session_id=session_id, error=f"{type(exc).__name__}: {exc}"[:200])
            await self._emit_capture_state("unavailable",
                                           reason=f"capture spawn failed: {exc}"[:256])
            raise
        # The session is up and capturing; tell the console what the pipeline is.
        await self._emit_capture_state("open")
        return {"listening": True, **ack, "simulated_capture": simulated,
                "session_mode": self._dictation_session_mode,
                "session_id": session_id,
                # BUG 6 diagnostics: which node this session captures from.
                "capture_target": str(getattr(self._capture_source, "target", None)
                                      or "default"),
                "connectivity": connectivity.as_dict()}

    #: H.4: seconds after session close before the mic-state probe runs.
    MIC_RELEASE_PROBE_DELAY_S = 5.0

    async def _mic_release_probe(self, session_id: str, task,
                                 target: str = "") -> None:
        """H.4 sensor: was the capture node actually RELEASED after the
        session closed? PipeWire node state ~5s after close — the
        in-use indicator lingering is privacy-adjacent evidence."""
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=600)
            except Exception:  # noqa: S110 - the probe is evidence, not cleanup
                pass
        await asyncio.sleep(self.MIC_RELEASE_PROBE_DELAY_S)
        verdict = "unknown"
        detail = "probe unavailable (pw-cli/pactl not found)"
        for argv in (("pw-cli", "ls", "Node"), ("pactl", "list", "sources")):
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
            except Exception:  # noqa: S112 - try the next probe; the
                continue        # final verdict line reports what happened
            text = out.decode("utf-8", "replace")
            state = self._probe_state(text, target)
            if state is not None:
                verdict = state
                detail = (f"{argv[0]} reports capture node "
                          f"{target or '(default)'} state {state} "
                          f"{self.MIC_RELEASE_PROBE_DELAY_S:g}s after close")
                break
            detail = (f"{argv[0]} ran but named no state for "
                      f"{target or '(default)'}")
        try:
            log_event("capture.node_state", session_id=session_id,
                      verdict=verdict, detail=detail)
        except Exception:  # noqa: S110 - a broken journal never kills a probe
            pass

    @staticmethod
    def _probe_state(text: str, target: str):
        """Find the capture node's state in pw-cli/pactl output (text
        shapes differ; best-effort, None when nothing matches)."""
        norm = text.replace("\r", "")
        blocks = norm.split("\n\n") if "\n\n" in norm else [norm]
        if target:
            chosen = [b for b in blocks if target in b]
        else:
            chosen = [b for b in blocks if "input" in b.lower()]
        for block in chosen or blocks:
            for line in block.splitlines():
                low = line.strip().lower()
                if low.startswith("state"):
                    tail = low.split("state", 1)[1]
                    for word in ("running", "idle", "suspended", "error",
                                 "unavailable", "streaming"):
                        if word in tail:
                            return word
        return None

    @staticmethod
    def _ptt_wait_budget(params: dict) -> float:
        """Validate the caller's optional PTT wait before allocating a waiter."""
        raw = params.get("wait_s", 0)
        if raw is None:
            return 0.0
        if isinstance(raw, bool):
            raise TypeError("parameter 'wait_s' must be a finite number of seconds")
        try:
            wait_s = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "parameter 'wait_s' must be a finite number of seconds") from exc
        if not math.isfinite(wait_s):
            raise ValueError("parameter 'wait_s' must be finite")
        if wait_s < 0:
            raise ValueError("parameter 'wait_s' must be non-negative")
        if wait_s > MAX_PTT_WAIT_S:
            raise ValueError(
                f"parameter 'wait_s' must not exceed {MAX_PTT_WAIT_S:g} seconds")
        return wait_s

    #: How long a cancel waits for the session to destroy its own buffer.
    CANCEL_JOIN_TIMEOUT_S = 2.0

    async def _cancel_dictation(self, params: dict, *,
                                cancel_source: str | None = None) -> dict:
        """Escape: end the capture, destroy the partial audio, keep nothing.

        Three things must be true before this answers, and the answer says
        which of them were (never assumes the third):

        1. the session stopped capturing (cancel_event + stop_event set);
        2. the partial buffer was ZEROIZED — done by the session itself, so
           the claim is only made when the session actually reports it;
        3. the capture node was released (aclose), so the mic is not held by
           a session nobody wants.

        No transcript, no dispatch, no speech. The journal carries a
        `capture.cancel` line from the session (F30) and a `cancel.release`
        line from here.
        """
        session_id = self._ptt_session_id
        self._ptt_log("ptt.cancel.received",
                      session_id=str(session_id or ""),
                      source=str(params.get("stop_source") or "cli"))
        log_event("cancel.requested", session_id=str(session_id or ""),
                  verdict="cancelled",
                  detail=f"source={params.get('stop_source') or 'cli'}")
        cancel_event = getattr(self, "_cancel_event", None)
        if cancel_event is None:
            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
        cancel_event.set()
        if self._stop_event:
            self._stop_event.set()
        task, self._dictation_task = self._dictation_task, None
        zeroized = False
        cancelled_task = False
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task),
                                       timeout=self.CANCEL_JOIN_TIMEOUT_S)
            except TimeoutError:
                # The session did not stop in time: kill the task and say so.
                # Claiming zeroization here would be exactly the kind of
                # unverified claim this lane exists to delete.
                task.cancel()
                cancelled_task = True
                await asyncio.gather(task, return_exceptions=True)
            except asyncio.CancelledError:
                cancelled_task = True
            else:
                result = None
                try:
                    result = task.result()
                except Exception:
                    result = None
                zeroized = bool(getattr(result, "cancelled", False))
        self.audio.end_ptt(cancelled=True)
        self.audio.release_capture()
        source, self._capture_source = self._capture_source, None
        released = False
        if source is not None:
            try:
                await source.aclose()
                released = True
            except Exception as exc:
                self._ptt_log("ptt.cancel.release_failed",
                              error=f"{type(exc).__name__}: {exc}"[:200])
        if self.mode == "listening":
            self.mode = "idle"
            await self.broadcast({"event": "status.changed", "mode": self.mode})
        self._ptt_released_at = time.monotonic()
        log_event("cancel.release", session_id=str(session_id or ""),
                  verdict="released" if released else "release_unproven",
                  detail=(f"zeroized={zeroized}; task_killed={cancelled_task}; "
                          f"node_released={released}; nothing transcribed"))
        self._ptt_log("ptt.cancel.done", session_id=str(session_id or ""),
                      zeroized=zeroized, released=released)
        await self._emit_capture_state("released", reason="cancelled")
        return {"cancelled": True, "session_id": session_id,
                "zeroized": zeroized, "task_killed": cancelled_task,
                "node_released": released, "transcribed": False,
                "mode": self.mode}

    async def _ptt_stop(self, params: dict) -> dict:
        """Release: acknowledge in-process, finish the session in the background.

        BUG 6 (owner repro 2026-10-20): this used to await the dictation task
        here, so the IPC reply (and therefore `assist dictate`) blocked behind
        the Live activity_end, the final transcript, cleanup and any command
        routing — up to the client's 90 s timeout, with Ctrl-C the only way
        out. A stop that queues behind transcription is not a stop. The reply
        now carries the session id; `ptt.result` (or the `ptt.result` event)
        delivers the transcript when it exists.

        No spoken ack is emitted on release: the caller asked to stop, and a
        fresh "On it." from the speakers is both noise and, if the mic is still
        open for a moment, more of her own audio to transcribe. `speak=False`
        also means the reply cannot wait on the boot-time ack cache warm.
        """
        if params.get("cancel"):
            self.desk.stops += 1            # the same key halts a job on the screen
            # Not a dispatch entry: a cancel rides ptt.stop with a flag, so the
            # bind needs no second route (and the handler table stays honest).
            return await self._cancel_dictation(
                params, cancel_source=params.get("stop_source"))
        wait_s = self._ptt_wait_budget(params)
        self._ptt_log("ptt.stop.received", session_id=str(self._ptt_session_id or ""))
        # Scene-3b sensor (2026-10-26): every stop entry leaves a schema line
        # FIRST — the next scene must distinguish "bind never fired" (no
        # stop.requested at all) from "stop arrived and failed" (a line here)
        # from text alone. Sources: cli | bind | watchdog.
        stop_source = str(
            params.get("stop_source")
            or ("watchdog" if params.get("watchdog") else "cli"))
        log_event("stop.requested", session_id=str(self._ptt_session_id or ""),
                  verdict="requested",
                  detail=f"source={stop_source}")
        self._stage(self._ptt_session_id, "release")
        ack = await self._ack({"kind": "on_it", "speak": False})
        task = self._dictation_task
        session_id = self._ptt_session_id
        if self.mode == "listening":
            self.mode = "transcribing"  # waiting on final + cleanup (§3.9 states)
            await self.broadcast({"event": "status.changed", "mode": self.mode})
            self._ptt_log("ptt.stop.mode_transcribing", session_id=str(session_id or ""))
        if self._stop_event:
            self._stop_event.set()
            self._ptt_log("ptt.stop.stop_event_set", session_id=str(session_id or ""))
        self._dictation_task = None

        self.audio.end_ptt()
        if task is not None:
            self._ptt_released_at = time.monotonic()
            self._ptt_log("ptt.stop.finish_spawn", session_id=str(session_id or ""))
            if session_id is not None:
                self._ptt_finishing.add(session_id)
                self._ptt_event_for(session_id)  # waiters can park before the finish
            self._track_task(asyncio.create_task(
                self._finish_dictation(task, params, session_id,
                                       self._dictation_session_mode)))
        elif not self._ptt_processing:
            # No release in flight: a second release is a no-op, and must not
            # clear the mode or release a parked switch while the first
            # session is still being transcribed.
            self.mode = "idle"
            await self.broadcast({"event": "status.changed", "mode": self.mode})
            await self._apply_pending_mode_switch()
            self._ptt_log("ptt.stop.no_task_idle", session_id=str(session_id or ""))
            # BUG 6d: a release with no task and nothing finishing means the
            # session state ended without a result (state reset, restart).
            # That is a terminal state — answer it explicitly from now on.
            if (session_id is not None and session_id not in self._ptt_results
                    and session_id not in self._ptt_finishing):
                self._ptt_log("ptt.stop.finished_without_result",
                              session_id=str(session_id or ""))
                self._ptt_mark_terminal(
                    session_id, self._ptt_unfinished_payload(session_id))

        if task is None:
            # Stream D (2026-10-26): double-stop idempotency. The
            # Win-first release can fire TWO release binds (both the
            # legacy bindr and the ignore_mods bindri match), and any
            # stop on an already-closed session must be a clean no-op —
            # WITH its own schema line, never a silent nothing.
            if self._ptt_processing:
                noop_reason = "finish-in-flight"
            elif session_id is not None and session_id in self._ptt_results:
                noop_reason = "already-closed"
            else:
                noop_reason = "no-active-session"
            log_event("stop.noop", session_id=str(session_id or ""),
                      verdict=noop_reason,
                      detail=(f"source={stop_source}; no active "
                              "dictation — idempotent no-op"))
        response = {"listening": False, **ack, "result": None,
                    "noop": task is None,
                    "processing": task is not None or self._ptt_processing,
                    "session_id": session_id,
                    "connectivity": self.mode_manager.status(refresh=False).as_dict()}
        # Explicit opt-in for scripts/tests that want the old one-shot shape.
        # The hotkey path never sets it; nothing here waits by default.
        if wait_s > 0:
            # BUG 6c/6d: bounded wait for THIS session's terminal answer —
            # the real result, a fail-fast dead capture, or an explicit
            # "finished without a result". Never an orphaned-event wait.
            answer = await self._ptt_wait_for(session_id, wait_s)
            if answer is not None:
                response["result"] = answer
                response["processing"] = False
                if answer.get("dead_fast"):
                    response["dead_fast"] = True
            else:
                # Budget spent with the finisher still in flight: report the
                # pre-stored result if one exists, honestly processing=True.
                response["result"] = self._ptt_results.get(session_id)
                response["processing"] = (session_id is not None
                                          and session_id in self._ptt_finishing)
            response["connectivity"] = self.mode_manager.status(refresh=False).as_dict()
        return response

    def _ptt_event_for(self, session_id: str | None) -> asyncio.Event:
        """The terminal event for ONE session (BUG 6d: per session, never a
        single global event a finishing-but-superseded session forgets to set)."""
        if session_id is None:  # pragma: no cover - defensive
            session_id = ""
        ev = self._ptt_result_events.get(session_id)
        if ev is None:
            ev = asyncio.Event()
            self._ptt_result_events[session_id] = ev
        return ev

    def _ptt_mark_terminal(self, session_id: str | None,
                           result: dict | None = None) -> dict | None:
        """Record the terminal state of a session and wake EVERY waiter.

        BUG 6d: terminal is per session and unconditional. The finisher of a
        session that was superseded mid-flight still resolves its waiters.
        When `result` is None the session already has a pre-stored result and
        only the terminal transition (finishing cleared, event set) remains.
        """
        if session_id is None:
            return result
        if result is not None:
            self._ptt_results[session_id] = result
            while len(self._ptt_results) > 8:
                evicted = next(iter(self._ptt_results))
                self._ptt_results.pop(evicted, None)
                self._ptt_result_events.pop(evicted, None)
        self._ptt_finishing.discard(session_id)
        self._ptt_event_for(session_id).set()
        return result

    def _ptt_unfinished_payload(self, session_id: str | None, *,
                                superseded_by: str | None = None) -> dict:
        """The explicit terminal answer for a session that ended with NO
        result (BUG 6d): superseded by a newer session, or its session state
        reset before a transcript existed. ptt.result must say so — never a
        silent None and never an unbounded wait for an event nobody will set.
        """
        if superseded_by is not None:
            error = (f"session {session_id} was superseded by session "
                     f"{superseded_by} and finished without a result")
        elif session_id == self._ptt_session_id:
            error = (f"session {session_id} finished without a result "
                     "(session state ended before a transcript was stored)")
        else:
            error = (f"session {session_id} finished without a result "
                     "(superseded, or unknown to this daemon)")
        return {"error": error,
                "session_id": session_id,
                "terminal": True,
                "finished_without_result": True,
                "superseded": superseded_by is not None,
                "text": "", "raw_text": "",
                "no_speech": False,
                "narration": "session finished without a result"}

    def _ptt_terminal_result(self, session_id: str | None) -> dict | None:
        """The terminal answer for a session, or None while one can still come.

        BUG 6d: terminal means either (a) a stored result — real, fail-fast
        dead-capture, or synthesized — or (b) a session that can no longer
        produce one (superseded / state reset / unknown), which answers with
        an explicit error payload. A session whose dictate task is still
        alive (listening, or a completed dictate awaiting release) is NOT
        terminal: `ptt.stop` can still harvest its real result.
        """
        if session_id is None:
            return None
        if session_id in self._ptt_finishing:
            return None
        if session_id in self._ptt_results:
            return self._ptt_results[session_id]
        if session_id == self._ptt_session_id and self._dictation_task is not None:
            return None
        self._ptt_log("ptt.result.finished_without_result",
                      session_id=str(session_id or ""))
        return self._ptt_mark_terminal(
            session_id, self._ptt_unfinished_payload(session_id))

    async def _ptt_wait_for(self, session_id: str | None,
                            wait_s: float) -> dict | None:
        """Wait for ONE session's terminal answer, bounded by wait_s.

        BUG 6d: waits on that session's own terminal event and re-checks
        terminal state on every wake — a real finish (even under a changed
        session id), a fail-fast dead capture, a supersede and a session
        state reset all resolve the waiter. An orphaned or missed signal can
        never park it past its budget.
        """
        deadline = time.monotonic() + max(wait_s, 0.0)
        while True:
            terminal = self._ptt_terminal_result(session_id)
            if terminal is not None:
                return terminal
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if session_id is not None and session_id == self._ptt_session_id:
                dead = self._ptt_is_dead_state(session_id)
                if dead.get("dead"):
                    self._ptt_log("ptt.result.dead_fast",
                                  session_id=str(session_id or ""),
                                  reason=dead.get("reason"))
                    fast = {"error": dead["reason"], "session_id": session_id,
                            "no_speech": True, "terminal": True,
                            "dead_fast": True,
                            "capture": {"node": self._ptt_capture_target or "unknown",
                                        "bytes": 0, "peak_rms": 0.0,
                                        "no_speech": True, "stalled": True},
                            "narration": "no speech captured",
                            "text": "", "raw_text": ""}
                    return self._ptt_mark_terminal(session_id, fast)
            ev = (self._ptt_result_events.get(session_id)
                  if session_id is not None else None)
            if ev is not None and not ev.is_set():
                try:
                    await asyncio.wait_for(ev.wait(), timeout=remaining)
                except TimeoutError:
                    return self._ptt_terminal_result(session_id)
                continue
            await asyncio.sleep(min(0.25, remaining))

    def _ptt_is_dead_state(self, session_id: str | None) -> dict:
        """BUG 6c: a released session whose capture will never produce stats.

        Fail-fast only — BUG 6d's terminal machinery owns every other outcome.
        The verdict is scoped to the daemon's *current* capture (the one
        `_capture_source` describes) and is measured from RELEASE: a long
        dictation is not a dead capture. This used to also run a synchronous
        store query on the event loop (and its result was never used).
        """
        if session_id is None or session_id != self._ptt_session_id:
            return {"dead": False}
        if session_id not in self._ptt_finishing:
            return {"dead": False}
        src = getattr(self, "_capture_source", None)
        if src is not None and getattr(src, "stalled", False):
            return {"dead": True,
                    "reason": "capture stalled — no bytes within stall timeout"}
        released_at = self._ptt_released_at or self._ptt_started_at
        if released_at is not None:
            stall = float(self.config.section("capture").get("stall_timeout_s", 8.0))
            if (time.monotonic() - released_at) > (stall + 3.0):
                return {"dead": True,
                        "reason": (f"capture dead — no stats {stall + 3:.0f}s "
                                   f"after release (target={self._ptt_capture_target})")}
        return {"dead": False}

    async def _finish_dictation(self, task: asyncio.Task, params: dict,
                                session_id: str | None,
                                session_mode: str = "narration") -> None:
        """The part of a release that is slow: final, cleanup, routing.

        Runs as its own tracked task. Broadcasts `ptt.result` and always clears
        the processing flag, so a failure here is reported rather than leaving
        ptt.result waiting forever.
        """
        self._ptt_log("ptt.finish.enter", session_id=str(session_id or ""), mode=session_mode)
        result: dict | None = None
        try:
            self._ptt_log("ptt.finish.await_task", session_id=str(session_id or ""), timeout=60)
            session = await asyncio.wait_for(task, timeout=60)
            self._ptt_log("ptt.finish.task_done", session_id=str(session_id or ""), no_speech=str(getattr(session, "no_speech", False)))
            no_speech = bool(getattr(session, "no_speech", False))
            no_final = bool(getattr(session, "no_final", False))
            result = {
                "text": (session.cleaned_text
                         if (session.cleaned_text and not session.flagged)
                         else session.raw_text),
                "raw_text": session.raw_text,
                "backend": session.backend,
                "inbox_path": session.inbox_path,
                "audio_path": session.audio_path,
                "clipboard": session.clipboard,
                "flagged": session.flagged,
                "confidence": session.confidence,
                "cloud_status": session.cloud_status,
                "queued_job_ids": session.queued_job_ids,
                "connectivity_mode": session.connectivity_mode,
                "notes": session.notes,
                "session_id": session.session_id,
                # BUG 6: the capture facts for this session (node/bytes/peak)
                # and the fail-fast verdict — ptt.result callers see WHY a
                # session is empty instead of waiting out their full budget.
                "capture": getattr(session, "capture", None),
                "no_speech": no_speech,
                "no_final": no_final,
                # Scene-1 merge gate: the model of record for this session —
                # surfaced as `model_version=` on the §4.8 schema lines.
                "model": getattr(session, "model", None),
                # Factual narration from real state (§13.1) — no model call.
                "narration": ("no speech captured" if no_speech else
                              "No final transcript received; captured audio is "
                              "retained for retry." if no_final else
                              self.governor.narrate_fact(
                                  "transcribe.done",
                                  {"words": len(session.raw_text.split()),
                                   "seconds": session.duration_s})),
            }
            # BH-K2: excise her own words if the mic caught them — a textual
            # match against what she actually said, never timing and never
            # filler resemblance. raw_text stays the ASR record (it matches
            # the stored transcript row); only the shown/routed text loses
            # her words, and the user's remainder is always kept.
            if getattr(session, "final_mark", None) is not None:
                self._stage(str(session_id or ""), "final", session.final_mark)
            stripped = self._strip_self_echo(result["text"])
            if stripped != result["text"]:
                result["text"] = stripped
                result["echo_suppressed"] = True
                if not stripped:
                    result["narration"] = "echo suppressed — own TTS captured as input"
                    if session_mode == "command":
                        result["command"] = None
                    # M-4: an early-dispatched reply for text that later
                    # strips to empty (the cleaned transcript matched her
                    # spoken words) must not speak — cancel it here.
                    early_echo = self._claim_early_reply(session_id)
                    if early_echo is not None:
                        early_echo[0].cancel()
                        early_echo[0].add_done_callback(self._consume_task_result)
            # The mode is captured at release time: a new dictation started
            # while this one is finishing must not reroute these words.
            # SILENCE HOTFIX rule 4: a silence-verdict session never reaches
            # the reply path — no canned filler, no fallback greeting, no
            # TTS. After the energy-floor discard its text is empty anyway;
            # `not no_speech` pins the invariant even if that ever changes.
            if (result["text"].strip() and not no_speech
                    and session_mode in ("command", "conversation", "narration")):
                # SILENCE HOTFIX rule 4 (preserved): empty / below-floor /
                # garbage sessions never reach the reply path — the gate is
                # the one the command path always had. A completed voice
                # turn WITH real text now answers in every session mode
                # (stream E: "the last code wall before her voice").
                veto = (self._command_gate(result)
                        if session_mode == "command" else None)
                if veto is not None:
                    # Nothing was routed, so nothing was executed. The words are
                    # still reported (they are the user's dictation, kept in the
                    # transcript row) and the reason is stated as a fact.
                    result["command"] = veto
                    result["narration"] = veto["note"]
                else:
                    # Her own words were already stripped from result["text"]
                    # above (BH-K2); what remains is the user's and may route.
                    reply_timeout_s = max(
                        0.1, min(10.0, float(self._chat_timeout_s)))
                    early = self._claim_early_reply(session_id)
                    reply_allowed, reply_why = (
                        (True, "early reply reused") if early is not None
                        else self.audio.claim_reply(session_id))
                    if not reply_allowed:
                        # The gate's own duplication guard: this session already
                        # has its one reply. Answer with the fact, not a second
                        # generation (F28).
                        self._dictate_log("dictate.reply_refused_duplicate",
                                          session_id=str(session_id or ""),
                                          reason=reply_why)
                        result["command"] = {
                            "reply": None, "suppressed": reply_why,
                            "note": "one utterance, one reply (F28) — the "
                                    "earlier reply for this session stands"}
                        reply_task = None
                    elif early is not None:
                        # M-4 early dispatch: chat started the moment the
                        # leg landed — reuse the SAME task (exactly one
                        # reply per session) with its true start mark.
                        reply_task, reply_started = early
                        self._stage(str(session_id or ""), "reply", reply_started)
                        self._dictate_log(
                            "dictate.reply_generation_reused",
                            session_id=str(session_id or ""),
                            elapsed_s=round(time.monotonic() - reply_started, 3))
                    else:
                        self._dictate_log(
                            "dictate.reply_generation_start",
                            session_id=str(session_id or ""),
                            timeout_s=reply_timeout_s)
                        # Schema line for the gate: the reply invocation is a
                        # journal fact, not only a persona-event whisper.
                        log_event("reply.invocation", session_id=str(session_id or ""),
                                  verdict="invoked",
                                  detail=(f"mode={session_mode}; "
                                          f"text_chars={len(result['text'])}; "
                                          f"speak={params.get('speak', True)}"))
                        reply_started = time.monotonic()
                        self._stage(str(session_id or ""), "reply", reply_started)
                        from .intents import route as route_intent

                        try:
                            parsed_intent = route_intent(result["text"])
                        except Exception:
                            parsed_intent = None
                        ask_params = {
                            "text": result["text"],
                            "speak": params.get("speak", True),
                            "session_id": str(session_id or ""),
                            # J3: the command floor needs to know how well this
                            # text was heard; None (unknown) never clears it.
                            "voice_confidence": result.get("confidence"),
                        }
                        if session_mode == "command":
                            # Known local commands keep their existing grammar
                            # path. Real, above-floor speech with no recognized
                            # task goes to a generated clarification, never a
                            # stock ack/greeting.
                            ask_params["unparsed_command"] = parsed_intent is None
                        reply_task = asyncio.create_task(self._ask(ask_params))
                    # F28: a refused claim has no reply to wait on — the
                    # sentence already in `result["command"]` is the answer.
                    if reply_task is not None:
                        try:
                            done, _pending = await asyncio.wait(
                                {reply_task}, timeout=reply_timeout_s,
                                return_when=asyncio.FIRST_COMPLETED)
                            if not done:
                                reply_task.cancel()
                                reply_task.add_done_callback(
                                    self._consume_task_result)
                                self._dictate_log(
                                    "dictate.reply_generation_timeout",
                                    session_id=str(session_id or ""),
                                    timeout_s=reply_timeout_s,
                                    elapsed_s=round(time.monotonic() - reply_started, 3))
                                result["command"] = {
                                    "reply": ("Dictation saved, but reply generation "
                                              "timed out."),
                                    "error": "reply generation timed out",
                                }
                            else:
                                result["command"] = reply_task.result()
                                self._dictate_log(
                                    "dictate.reply_generation_done",
                                    session_id=str(session_id or ""),
                                    elapsed_s=round(time.monotonic() - reply_started, 3))
                        except asyncio.CancelledError:
                            if not reply_task.done():
                                reply_task.cancel()
                                reply_task.add_done_callback(
                                    self._consume_task_result)
                            self._dictate_log(
                                "dictate.reply_generation_cancelled",
                                session_id=str(session_id or ""))
                            raise
                        except Exception as exc:
                            self._dictate_log(
                                "dictate.reply_generation_failed",
                                session_id=str(session_id or ""),
                                error=f"{type(exc).__name__}: {exc}"[:200])
                            result["command"] = {
                                "reply": ("Dictation saved, but reply generation "
                                          "failed."),
                                "error": str(exc)[:200],
                            }
                # Narration (the dictation pillar) keeps its factual
                # report as the narration line — her spoken answer rides
                # in the reply. Command and conversation let the reply
                # BE the narration, as the command path always did.
                if (isinstance(result.get("command"), dict)
                        and session_mode != "narration"):
                    result["narration"] = result["command"].get(
                        "reply", result["narration"])
        except Exception as exc:
            timed_out = isinstance(exc, TimeoutError)
            error = ("session never finished — treating as no speech captured"
                     if timed_out else f"dictation did not finish cleanly: {exc}")
            self._ptt_log("ptt.finish.exception", session_id=str(session_id or ""), error=error[:200], timed_out=str(timed_out))
            result = {"error": error,
                      "session_id": session_id,
                      # BUG 6: a session that cannot even finish is a dead
                      # session. ptt.result must say so NOW, not after the
                      # caller's wait budget expires.
                      "no_speech": True,
                      "capture": {"node": self._ptt_capture_target or "unknown", "bytes": 0, "peak_rms": 0.0, "no_speech": True, "stalled": True} if timed_out else None,
                      "narration": "no speech captured"}
        finally:
            self._ptt_log("ptt.finish.finally", session_id=str(session_id or ""), has_result=str(result is not None))
            # M-4: an early reply the gate never claimed (veto, silence,
            # echo, or a session that errored out) must not speak for a
            # turn that never completed — cancel it, exactly-one-reply.
            orphan = self._claim_early_reply(session_id)
            if orphan is not None:
                orphan[0].cancel()
                orphan[0].add_done_callback(self._consume_task_result)
            if session_id is not None:
                self._ptt_last_result = result
                self._ptt_last_session_id = session_id
                self._ptt_results[session_id] = result
                while len(self._ptt_results) > 8:
                    evicted = next(iter(self._ptt_results))
                    self._ptt_results.pop(evicted, None)
                    self._ptt_result_events.pop(evicted, None)
                # The session is OVER here — which is exactly what lets a
                # parked mode switch apply below (_session_active consults
                # _ptt_processing). The result is already retrievable by
                # session id; the terminal event comes after the switch.
                self._ptt_finishing.discard(session_id)
                # §4.8 schema lines: session.close (+ a quota counter line so
                # every session end carries today's spend on stdout).
                capture = (result or {}).get("capture") or {}
                model_of_record = (result or {}).get("model")
                # G.6: every session ends with its measured stage table
                # (a no-reply session emits here; a reply session emits at
                # speech completion, so this call is its backstop).
                self._emit_latency_table(session_id)
                transcript_state = ("no_speech" if (result or {}).get("no_speech")
                                    else "no_final" if (result or {}).get("no_final")
                                    else "final")
                log_event("session.close", session_id=session_id,
                          peak=capture.get("peak"),
                          verdict=("silence" if (result or {}).get("no_speech")
                                   else "closed"),
                          detail=((f"model_version={model_of_record}; "
                                   if model_of_record else "")
                                  + f"{self._dictation_session_mode or 'narration'} "
                                  f"session closed — "
                                  f"text_chars={len(str((result or {}).get('text') or ''))} "
                                  f"({transcript_state})"
                                  + (f"; audio kept at {(result or {}).get('audio_path')}"
                                     if (result or {}).get("audio_path") else "")))
                try:
                    day = day_start_iso()
                    log_event("quota.counter", session_id=session_id,
                              verdict="counted",
                              detail=(f"today: {self.store.user_turn_calls_since(day)} "
                                      f"user-turn call(s), "
                                      f"{self.store.housekeeping_calls_since(day)} "
                                      "housekeeping call(s) on the ledger"))
                except Exception:  # noqa: S110 - a counter read never breaks close
                    pass
            # SILENCE HOTFIX rule 1: console status carries the last
            # finished session's plain line — a silence verdict leaves
            # "she heard nothing"; a session with a real transcript clears
            # it. A finisher landing under a NEWER session never touches
            # the newer session's line (same guard as the mode reset).
            if session_id is not None and self._ptt_session_id == session_id:
                self._last_session_line = (
                    HEARD_NOTHING if (result or {}).get("no_speech") else None)
            # A result may finish after the owner has already started the next
            # dictation. It is still retrievable by session id, but it must not
            # set the mode to idle or release a parked mode switch under the
            # new session's feet.
            if session_id is not None and self._ptt_session_id == session_id:
                self.mode = "idle"
                # Ordering matters: the session is over (so a parked mode
                # switch may apply), and only then is its waiter released —
                # a waiter that woke before the switch would report the
                # pre-switch connectivity and look like the parked switch was
                # lost.
                try:
                    await self._await_dictate_step(
                        "dictate.pending_mode_switch",
                        self._apply_pending_mode_switch(),
                        session_id=session_id, timeout_s=1.0)
                except Exception as exc:
                    # A switch never blocks the already-stored dictation result.
                    self._dictate_log(
                        "dictate.pending_mode_switch_ignored",
                        session_id=str(session_id or ""),
                        error=f"{type(exc).__name__}: {exc}"[:200])
            if session_id is not None:
                # BUG 6d: unconditional. The old code set the (single, global)
                # result event only while this session was still the daemon's
                # current one — a finish landing under a changed session id
                # completed silently and its ptt.result waiter hung on an
                # orphaned event. Every session's waiters wake on its own
                # terminal transition, superseded or not.
                self._ptt_event_for(session_id).set()
            async def _broadcast_result_events():
                await self.broadcast({"event": "ptt.result",
                                      "session_id": session_id,
                                      "result": result})
                if self._ptt_session_id == session_id:
                    await self.broadcast({"event": "status.changed",
                                          "mode": self.mode})

            try:
                await self._await_dictate_step(
                    "dictate.result_broadcast", _broadcast_result_events(),
                    session_id=session_id, timeout_s=1.0)
            except Exception as exc:
                self._dictate_log(
                    "dictate.result_broadcast_ignored",
                    session_id=str(session_id or ""),
                    error=f"{type(exc).__name__}: {exc}"[:200])
            # The session is over: the pipeline is closed, or a newer session
            # is already live — tell the shell the honest current state.
            await self._emit_live_capture_state(reason="session finished")

    async def _ptt_result(self, params: dict) -> dict:
        """Fetch the terminal answer for ONE session, optionally waiting.

        BUG 6d (hardware report 2026-10-20): this resolves on ANY terminal
        state of the requested session — the real transcript, a fail-fast
        dead capture, or an explicit "finished without a result" payload when
        the session was superseded or its state restarted. The old code
        waited on one global event that only the *current* session's finish
        ever set, so a finish landing under a changed session id orphaned the
        waiter (the hardware hang); a session that ended without a result
        just returned a silent None. Both now answer explicitly and promptly.
        """
        requested = params.get("session_id") or None
        if requested is None:
            requested = self._ptt_session_id or self._ptt_last_session_id
        wait_s = self._ptt_wait_budget(params)
        answer = None
        if requested is not None and wait_s > 0:
            answer = await self._ptt_wait_for(requested, wait_s)
        if answer is None:
            answer = self._ptt_terminal_result(requested)
        response = {
            "session_id": requested,
            "processing": (requested is not None
                           and requested in self._ptt_finishing),
            "result": answer,
            "found": (answer is not None or requested is None
                      or requested == self._ptt_last_session_id
                      or requested == self._ptt_session_id),
            "connectivity": self.mode_manager.status(refresh=False).as_dict(),
        }
        if answer is not None:
            response["terminal"] = True
            if answer.get("dead_fast"):
                response["dead_fast"] = True
        return response

    async def _transcribe_file(self, params: dict) -> dict:
        from pathlib import Path

        path = Path(str(params.get("path", ""))).expanduser()
        if not path.exists():
            raise ValueError(f"no such audio file: {path}")
        session = await self.dictation.transcribe_file(path)
        return {"text": (session.cleaned_text
                         if (session.cleaned_text and not session.flagged)
                         else session.raw_text),
                "raw_text": session.raw_text, "backend": session.backend,
                "inbox_path": session.inbox_path, "flagged": session.flagged,
                "clipboard": session.clipboard, "confidence": session.confidence,
                "cloud_status": session.cloud_status,
                "queued_job_ids": session.queued_job_ids,
                "connectivity_mode": session.connectivity_mode}

    # -- organiser (Phase 3: shadow only — these handlers cannot move files) --
    async def _index_run(self, params: dict) -> dict:
        results = await asyncio.to_thread(self.organiser.index_roots)
        return {"roots": results,
                "note": "local indexing only; never_send content stays on this machine"}

    async def _plan_build(self, params: dict) -> dict:
        """Long work goes async immediately (§18 rule 5): return at once
        with the plan id; progress + completion ride the event stream."""
        roots = self.config.organise_roots()
        if params.get("root"):
            roots = [r for r in roots if r["path"] == str(params["root"])]
        if not roots:
            raise ValueError("no organise roots configured — add [[organise.roots]] "
                             "to config.toml (roots start in shadow mode, §4.3)")
        connectivity = await self._connectivity_snapshot()
        wants_tiers = bool(params.get("tiers"))
        queue_tiers = wants_tiers and connectivity.is_offline
        started = []
        for spec in roots:
            # Reserve the plan row on the loop thread so plan.show works
            # from the first millisecond; heavy lifting runs to_thread.
            plan_id = self.store.create_plan(iso_now(), spec["path"],
                                             spec.get("mode", "shadow"))
            loop = asyncio.get_running_loop()

            def progress(event, _loop=loop):
                _loop.call_soon_threadsafe(
                    lambda e=event: asyncio.create_task(self.broadcast(e)))

            async def _run(spec=spec, plan_id=plan_id, progress=progress):
                try:
                    await asyncio.to_thread(
                        self.organiser.build_plan, spec,
                        progress=progress, plan_id=plan_id,
                        with_llm_tiers=wants_tiers and not queue_tiers)
                    if queue_tiers:
                        job_id = self.cloud_queue.enqueue_plan_tiers(
                            spec["path"], source_plan_id=plan_id)
                        await self.broadcast({
                            "event": "plan.tiers_queued", "plan_id": plan_id,
                            "job_id": job_id,
                            "note": "Tier 0 is local; Tier 1/2 judgement is parked",
                        })
                except Exception as exc:
                    # BH-K30: build_plan marks its own failures, but a
                    # failure before its try (bad root mode) or after it
                    # (tier enqueue) left this row 'building' forever.
                    plan = self.store.get_plan(plan_id)
                    if plan is not None and plan.get("status") == "building":
                        self.store.finish_plan(
                            plan_id, total=0, placed=0, abstained=0,
                            shadow_log_path=None, stats_json="{}",
                            error=f"{type(exc).__name__}: {exc}")
                    await self.broadcast({"event": "error", "error": str(exc),
                                          "plan_id": plan_id})

            task = asyncio.create_task(_run())
            self._plan_tasks[plan_id] = task
            task.add_done_callback(
                lambda _t, pid=plan_id: self._plan_tasks.pop(pid, None))
            started.append({"plan_id": plan_id, "root": spec["path"], "status": "building",
                            "tiers": "queued-offline" if queue_tiers else (
                                "enabled" if wants_tiers else "tier0-only")})
        return {"started": started, **await self._ack({"kind": "on_it"}),
                "connectivity": connectivity.as_dict()}

    async def _plan_show(self, params: dict) -> dict:
        plan_id = int(params.get("plan_id", 0))
        plan = self.store.get_plan(plan_id)
        if plan is None:
            raise ValueError(f"no plan {plan_id} — see plan.list")
        return {"plan": plan,
                "items": self.store.plan_items(plan_id, params.get("decision"))}

    async def _plan_list(self, params: dict) -> dict:
        return {"plans": self.store.list_plans(int(params.get("limit", 20)))}

    async def _docs_search(self, params: dict) -> dict:
        query = str(params.get("query", "")).strip()
        if not query:
            raise ValueError("docs.search needs params.query")
        return {"results": self.store.search_documents(query), "engine":
                "fts5" if self.store.fts5_available else "like-fallback"}

    def _root_spec_for_plan(self, plan_id: int) -> dict:
        plan = self.store.get_plan(plan_id)
        if plan is None:
            raise ValueError(f"no plan {plan_id}")
        for spec in self.config.organise_roots():
            if spec["path"] == plan["root"]:
                return spec
        raise ValueError(f"plan {plan_id} root {plan['root']} no longer configured")

    async def _plan_apply(self, params: dict) -> dict:
        """THE write path (Phase 4). Refuses shadow roots in Executor."""
        from dataclasses import asdict

        plan_id = int(params["plan_id"])
        spec = self._root_spec_for_plan(plan_id)
        report = await asyncio.to_thread(
            self.executor.apply_plan, plan_id, spec,
            include_review=bool(params.get("include_review")),
            allow_tripwire=bool(params.get("allow_tripwire")))
        await self.broadcast({"event": "op.applied", "plan_id": plan_id,
                              "applied": report.applied, "conflicts": report.conflicts})
        narration = self.governor.narrate_fact(
            "organise.summary",
            {"filed": report.applied, "review": len(report.refused),
             "unsorted": report.conflicts})
        return {**asdict(report), "narration": narration}

    async def _review_list(self, params: dict) -> dict:
        plan_id = params.get("plan_id")
        plans = [int(plan_id)] if plan_id else [p["id"] for p in self.store.list_plans(5)]
        items = []
        for pid in plans:
            items.extend(self.store.plan_items(pid, "review"))
        return {"review_items": items}

    async def _review_decide(self, params: dict) -> dict:
        item_id = _int_param(params, "item_id")
        verdict = params.get("verdict")
        if verdict not in ("approve", "reject"):
            raise ValueError("verdict must be approve|reject")
        decision = "auto" if verdict == "approve" else "rejected"
        if not self.store.set_item_decision(item_id, decision):
            raise ValueError(f"no review item {item_id}")
        return {"item_id": item_id, "decision": decision}

    async def _undo(self, params: dict) -> dict:
        from .executor import parse_since

        # Owner ruling 2026-11-04 ("make her hands work"): scoped undo fails
        # closed until the single-op review pilot exists. Canonical entry — the
        # typed intent and the undo RPC both land here (intents.py aliases
        # included); the scopeless path keeps the executor's own refusal.
        if (params.get("since") or params.get("op_id") is not None
                or params.get("plan_id") is not None):
            raise ValueError("scoped undo is refused until the review pilot "
                             "exists — nothing undone, no file moved")
        since = parse_since(str(params["since"])) if params.get("since") else None
        return await asyncio.to_thread(
            self.executor.undo, op_id=params.get("op_id"),
            plan_id=params.get("plan_id"), since_iso=since)

    # -- single-op undo review pilot (owner ruling 2026-11-04) --------------
    #
    # Design: docs/design/2026-11-04-undo-consent-seam.md. The guard in
    # `_undo` keeps refusing EVERY scoped undo and stays byte-identical; this
    # seam is the one blessed path and it is narrower than the rule it bends:
    # exactly one operation, pre-verified before the owner is asked,
    # re-verified before it runs, and single-use. A Yes approves a snapshot,
    # never a query. Containment is this daemon route only — `cli.py`'s
    # DaemonUnavailable fallback calls Executor.undo directly and is NOT
    # contained here (global enforcement is a separate ruling).

    UNDO_ASK_TTL_S = 600.0

    def _undo_preverify(self, row: dict) -> list[str]:
        """The executor's own three per-op facts, asked BEFORE the owner is.

        A scope that cannot execute is never offered for approval.
        """
        from .safety import try_sha256_file

        problems: list[str] = []
        # executor.py:462 swaps: op["dst"] is the CURRENT home, op["src"] the
        # original location. Pre-verify in that same orientation or the check
        # refuses (or worse, blesses) the wrong path.
        current, original = Path(str(row.get("dst"))), Path(str(row.get("src")))
        expected = row.get("sha256_after") or row.get("sha256_before")
        if not current.exists():
            problems.append(f"{current} no longer exists")
        elif expected and try_sha256_file(current) != expected:
            problems.append(f"{current} changed since the operation")
        if original.exists() and try_sha256_file(original) != (expected or ""):
            problems.append(f"{original} is occupied by different content")
        return problems

    def _undo_drift(self, snapshot: dict, row: dict | None) -> list[str]:
        """Every bound field re-read at apply; any difference is total."""
        if row is None:
            return ["the operation row is gone"]
        drift = [f"{field} changed" for field in
                 ("plan_id", "ts", "op", "src", "dst", "sha256_before",
                  "sha256_after", "status")
                 if row.get(field) != snapshot.get(field)]
        if not drift:
            drift = self._undo_preverify(row)
        return drift

    async def _undo_prepare(self, params: dict) -> dict:
        """Resolve ONE operation, pre-verify it, and hand back an immutable
        ask. Writes nothing; the ask is memory-only and single-use."""
        self._require_ipc_owner()
        from .executor import parse_since

        since = parse_since(str(params["since"])) if params.get("since") else None
        op_id = params.get("op_id")
        plan_id = params.get("plan_id")
        if since is None and op_id is None and plan_id is None:
            raise ValueError("undo review needs a scope (op_id, plan_id or since)")
        if op_id is not None:
            row = await asyncio.to_thread(self.store.get_operation, int(op_id))
            rows = ([row] if row and row.get("status") in
                    ("committed", "copied", "intent") else [])
        else:
            rows = await asyncio.to_thread(
                self.store.undoable_operations, plan_id=plan_id, since_iso=since)
        if not rows:
            raise ValueError("nothing undoable in that scope — no ask is raised")
        if len(rows) > 1:
            raise ValueError(
                f"the review pilot handles one operation at a time; that scope "
                f"resolves to {len(rows)} — pass an op_id and prepare again")
        row = rows[-1]
        blockers = self._undo_preverify(row)
        if blockers:
            raise ValueError("cannot offer that undo — " + "; ".join(blockers)
                             + " (nothing is asked, nothing is undone)")
        snapshot = {
            "op_id": row["id"], "plan_id": row.get("plan_id"),
            "ts": row.get("ts"), "op": row.get("op"), "src": row.get("src"),
            "dst": row.get("dst"), "sha256_before": row.get("sha256_before"),
            "sha256_after": row.get("sha256_after"), "status": row.get("status"),
        }
        ask_sha = hashlib.sha256(json.dumps(
            snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        now = time.monotonic()
        for stale in [tok for tok, ask in self._undo_asks.items()
                      if now > ask["expires_at"]]:
            self._undo_asks.pop(stale, None)
        token = uuid.uuid4().hex
        self._undo_asks[token] = {"snapshot": snapshot, "ask_sha256": ask_sha,
                                  "prepared_at": now,
                                  "expires_at": now + self.UNDO_ASK_TTL_S,
                                  "used": False}
        log_event("undo.prepare", verdict="prepared",
                  detail=(f"ask_sha256={ask_sha[:16]}; op_id={snapshot['op_id']}; "
                          f"op={snapshot['op']}; expires_in_s="
                          f"{self.UNDO_ASK_TTL_S:g}; open_asks="
                          f"{len(self._undo_asks)}"))
        return {"token": token, "ask_sha256": ask_sha, "snapshot": snapshot,
                "prepared_at": iso_now(), "age_s": 0.0,
                "expires_in_s": self.UNDO_ASK_TTL_S,
                # F21: consent is READ. No voiced Yes/No prompt exists, and a
                # caller cannot make one by asking politely for speech.
                "spoken": False,
                "speech_suppressed": ("F21 — consent is asked in text only; "
                                      "there is no voiced Yes/No prompt")}

    async def _undo_apply(self, params: dict) -> dict:
        """Answer one ask. No is terminal; a lapsed ask is terminal; Yes
        re-verifies the whole snapshot and refuses totally on any drift."""
        principal = self._require_ipc_owner()
        actor = f"owner-ipc uid={principal.uid} pid={principal.pid}"
        decision = str(params.get("decision") or "").strip().lower()
        token = str(params.get("token") or "").strip()
        if decision not in ("yes", "no"):
            raise ValueError("undo.apply needs decision 'yes' or 'no'")
        ask = self._undo_asks.get(token)
        if ask is None:
            raise ValueError("unknown undo ask — prepare a fresh one")
        if ask["used"]:
            raise ValueError("that ask was already answered — prepare a fresh one")
        age = time.monotonic() - ask["prepared_at"]
        if time.monotonic() > ask["expires_at"]:
            ask["used"] = True
            self._undo_asks.pop(token, None)
            log_event("undo.apply", level="warn", verdict="lapsed",
                      detail=(f"ask_sha256={ask['ask_sha256'][:16]}; "
                              f"age_s={age:.1f}; {actor}; LAPSED — a lapsed ask "
                              f"needs a fresh prepare, never a Yes"))
            raise ValueError(f"that ask lapsed after {age:.0f}s — prepare a "
                             f"fresh one (a lapsed ask cannot be approved)")
        if decision == "no":
            ask["used"] = True      # terminal; kept so a replay says so
            log_event("undo.apply", verdict="declined",
                      detail=(f"ask_sha256={ask['ask_sha256'][:16]}; "
                              f"age_s={age:.1f}; {actor}; declined — nothing "
                              f"was undone"))
            self.store.log_persona_event(
                iso_now(), "ack",
                json.dumps({"ack": "declined",
                            "ask_sha256": ask["ask_sha256"]}))
            return {"undone": 0, "problems": [], "decision": "no",
                    "ask_sha256": ask["ask_sha256"], "age_s": round(age, 1),
                    "spoken": False,
                    "speech_suppressed": ("F21 — the No persona line stays "
                                          "text; nothing was undone")}
        row = await asyncio.to_thread(
            self.store.get_operation, int(ask["snapshot"]["op_id"]))
        drift = self._undo_drift(ask["snapshot"], row)
        if drift:
            ask["used"] = True      # terminal: drifted asks are not retried
            log_event("undo.apply", level="warn", verdict="drifted",
                      detail=(f"ask_sha256={ask['ask_sha256'][:16]}; "
                              f"drift={'; '.join(drift)}; {actor}; refused — "
                              f"nothing was undone"))
            raise ValueError("undo refused, nothing was undone — "
                             + "; ".join(drift) + " (prepare a fresh ask)")
        ask["used"] = True        # single-use, consumed BEFORE execution
        result = await asyncio.to_thread(
            self.executor.undo, op_id=int(ask["snapshot"]["op_id"]))
        log_event("undo.apply", verdict="approved",
                  detail=(f"ask_sha256={ask['ask_sha256'][:16]}; "
                          f"op_id={ask['snapshot']['op_id']}; age_s={age:.1f}; "
                          f"{actor}; undone={result.get('undone')}"))
        return {**result, "decision": "yes",
                "ask_sha256": ask["ask_sha256"], "age_s": round(age, 1),
                "spoken": False,
                "speech_suppressed": ("F21 — consent is text only; the outcome "
                                      "is reported, not voiced")}

    async def _verify(self, params: dict) -> dict:
        from .executor import parse_since

        since = parse_since(str(params["since"])) if params.get("since") else None
        return await asyncio.to_thread(self.executor.verify, since_iso=since)

    def _read_fact(self, fact_id: int, *, active: bool = True) -> dict | None:
        """Read a fact row back. `list_facts` is the store's only fact reader
        and the corpus is small by design (§16), so this is a scan — never a
        guess from the write call's return value."""
        for row in self.store.list_facts(active_only=False):
            if int(row["id"]) == int(fact_id):
                if active and not row.get("active"):
                    return None
                return row
        return None

    async def _memory_remember(self, params: dict) -> dict:
        """Store a fact, then PROVE it before claiming it.

        The claim used to be a hardcoded sentence next to an id nobody read
        back. Now the reply is the row: if the id does not read back active,
        this raises rather than saying "stored".
        """
        text = str(params["text"]).strip()
        kind = str(params.get("kind", "profile"))
        fact_id = await asyncio.to_thread(self.memory.remember, text, kind=kind)
        row = await asyncio.to_thread(self._read_fact, fact_id)
        if row is None:
            raise ValueError(
                f"remember returned fact #{fact_id} but no active fact reads "
                f"back — refusing to claim it was stored")
        return {
            "fact_id": int(fact_id),
            "kind": str(row["kind"]),
            "source": str(row["source"]),
            "confidence": row.get("confidence"),
            "active": True,
            # Declarations, not queries: facts persist until `forget`.
            "retention": "until_forgotten",
            "restore": "row_preserved_no_api",
            "stored": (f"fact #{int(fact_id)} ({row['source']}) — "
                       f"inspect anytime: assist memory"),
        }

    async def _memory_list(self, params: dict) -> dict:
        return {"facts": self.memory.beliefs(params.get("kind"))}

    async def _memory_forget(self, params: dict) -> dict:
        """Deactivate facts and name EXACTLY which ones.

        A count alone is unknowable-after-the-fact: the row keeps no record of
        who deactivated it. So the ids are collected at decision time, their
        resulting state is read back, and the things this database cannot give
        (a version, a durable receipt) are declared absent rather than implied.
        """
        topic = str(params["topic"])
        count, ids = await asyncio.to_thread(
            self.store.forget_facts_detailed, topic)
        rows = {int(r["id"]): r
                for r in await asyncio.to_thread(
                    self.store.list_facts, active_only=False)}
        facts = []
        for fid in ids:
            row = rows.get(int(fid))
            facts.append({
                "id": int(fid),
                "kind": None if row is None else row.get("kind"),
                "ts": None if row is None else row.get("ts"),
                # Read back, never assumed: "still-active" would mean the
                # UPDATE did not take, and that must be visible, not smoothed.
                "state": ("unknown" if row is None
                          else ("inactive" if not row.get("active")
                                else "still-active")),
            })
        return {
            "forgotten": int(count),
            "fact_ids": [int(i) for i in ids],
            "facts": facts,
            # D4, ruled 2026-11-05: convention first — the decision identity is
            # a correlation id plus its timestamp, not a receipts table.
            "corr_id": uuid.uuid4().hex,
            "corr_ts": iso_now(),
            "declared": {
                "versions": "absent — facts carry no version column",
                "durable_receipt": ("absent — no receipts table; corr_id + "
                                    "corr_ts is the decision identity"),
            },
        }

    async def _memory_recall(self, params: dict) -> dict:
        hits = await asyncio.to_thread(self.memory.recall, str(params["query"]))
        return {"hits": [{"source": h.source, "ref": h.ref, "text": h.text,
                          "score": round(h.score, 4)} for h in hits]}

    async def _embed_run(self, params: dict) -> dict:
        count = await asyncio.to_thread(self.organiser._embed_new_chunks)
        return {"embedded": count, "embedder": self.memory.embedder.name}

    async def _meeting_start(self, params: dict) -> dict:
        """Dual-channel capture (Phase 6). Channels stay separate so
        diarization is exact. Same idle-safe rules as ptt."""
        if self._meeting is not None:
            return {"state": "already-meeting"}
        from .capture import DualCapture

        meeting_cfg = self.config.section("meeting")

        def make_source(target: str | None):
            if params.get("source") == "simulated" or params.get("simulation"):
                return _capture_cls("SimulatedCapture")(speech_frames=100_000, frame_ms=30, realtime=True)
            try:
                return _capture_cls("PipeWireCapture")(target, frame_ms=30)
            except RuntimeError:  # headless: simulated keeps pipeline exercisable
                return _capture_cls("SimulatedCapture")(speech_frames=100_000, frame_ms=30, realtime=True)

        # BH-K21: [meeting] mic_target overrides, but the documented
        # [capture] mic_target is the fallback (dictate/hotword resolve
        # capture -> meeting; meeting used to ignore [capture] entirely
        # and silently record the PipeWire default).
        mic = make_source(meeting_cfg.get("mic_target")
                          or self.config.section("capture").get("mic_target")
                          or None)
        system = make_source(meeting_cfg.get("system_target") or None)
        dual = DualCapture(mic, system)
        frames: dict[str, list[bytes]] = {"mic": [], "sys": []}

        async def collect():
            async for mic_frame, sys_frame in dual.frames():
                frames["mic"].append(mic_frame)
                frames["sys"].append(sys_frame)

        session_id = uuid.uuid4().hex
        self.mode = "meeting"
        await self.broadcast({"event": "status.changed", "mode": self.mode})
        self._meeting = {"session_id": session_id, "dual": dual, "frames": frames,
                         "task": asyncio.create_task(collect()),
                         "started_mono": time.monotonic(),
                         "started_at": iso_now()}
        return {"state": "meeting"}

    async def _meeting_stop(self, params: dict) -> dict:
        task = asyncio.current_task()
        if task is not None:
            self._meeting_stop_tasks.add(task)
        try:
            return await self._meeting_stop_impl(params)
        finally:
            if task is not None:
                self._meeting_stop_tasks.discard(task)
            if self._meeting is None and self.mode == "meeting":
                self.mode = self._meeting_mode()

    async def _meeting_stop_impl(self, request: dict) -> dict:
        if self._meeting is None:
            return {"state": "idle", "note": "no meeting in progress"}
        deadline = time.monotonic() + self._meeting_stop_timeout_s
        meeting, self._meeting = self._meeting, None
        capture_close = asyncio.create_task(meeting["dual"].aclose())
        capture_error = None
        try:
            try:
                await asyncio.shield(capture_close)
            except asyncio.CancelledError:
                close_result, = await asyncio.gather(
                    capture_close, return_exceptions=True)
                if isinstance(close_result, BaseException):
                    print("[assistd] meeting capture cleanup failed during stop "
                          f"cancellation: {type(close_result).__name__}: {close_result}",
                          file=sys.stderr, flush=True)
                raise
            except Exception as exc:
                capture_error = exc
        finally:
            meeting["task"].cancel()
            await asyncio.gather(meeting["task"], return_exceptions=True)
        from datetime import datetime

        from .capture import write_wav

        session_id = str(meeting.get("session_id") or uuid.uuid4().hex)
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        raw_stem = f"meeting-{stamp}-{session_id}"
        rate = int(self.config.section("capture").get("sample_rate", 16000))
        mic_wav = write_wav(self.config.data_dir / "audio" / f"{raw_stem}-mic.wav",
                            meeting["frames"]["mic"], rate)
        sys_wav = write_wav(self.config.data_dir / "audio" / f"{raw_stem}-system.wav",
                            meeting["frames"]["sys"], rate)
        self._meeting_processing.add(session_id)
        self.mode = self._meeting_mode()
        await self.broadcast({"event": "status.changed", "mode": self.mode})
        try:
            if capture_error is not None:
                raise RuntimeError(
                    "meeting capture close failed; raw audio retained "
                    f"at {mic_wav} and {sys_wav}") from capture_error
            try:
                title = request.get("title")
                pyannote_refine = bool(self.config.section("meeting").get(
                    "pyannote_refine"))
                if self.client.mode != "mock":
                    result = await self.meetings.transcribe_dual_async(
                        mic_wav, sys_wav, title=title,
                        pyannote_refine=pyannote_refine, deadline=deadline)
                else:
                    result = await asyncio.to_thread(
                        self.meetings.transcribe_dual, mic_wav, sys_wav,
                        title=title, pyannote_refine=pyannote_refine,
                        deadline=deadline)
            except TimeoutError as exc:
                raise TimeoutError(
                    "meeting transcription deadline expired; raw audio retained "
                    f"at {mic_wav} and {sys_wav}") from exc
        finally:
            self._meeting_processing.discard(session_id)
            self.mode = self._meeting_mode()
            await self.broadcast({"event": "status.changed", "mode": self.mode})
            await self._apply_pending_mode_switch()
        return {"state": self.mode, "note_path": str(result.note_path),
                "turns": len(result.turns), "backend": result.backend,
                "transcript_preview": result.transcript[:400],
                "connectivity": self.mode_manager.status(refresh=False).as_dict()}

    # -- event transcriber (Blueprint v2 P0) --------------------------------
    async def _event_start(self, params: dict) -> dict:
        """Segmented live transcription. Sibling of meeting mode (§11): the
        recording is the truth; transcription may fail, capture may not."""
        return await self.event_service.start(
            title=params.get("title"),
            speakers=params.get("speakers"),
            segment_minutes=params.get("segment_minutes"),
            source=params.get("source"),
            battery_ok=bool(params.get("battery_ok")),
            no_transcribe=bool(params.get("no_transcribe")))

    async def _event_stop(self, params: dict) -> dict:
        return await self.event_service.stop()

    async def _event_status(self, params: dict) -> dict:
        return self.event_service.status()

    async def _event_edit(self, params: dict) -> dict:
        return self.event_service.edit_segment(
            int(params["segment"]), str(params["base_text"]), str(params["text"]))

    async def _event_rename(self, params: dict) -> dict:
        return self.event_service.rename_speaker(
            str(params["selector"]), str(params["new_name"]))

    async def _event_export(self, params: dict) -> dict:
        return self.event_service.export_document(str(params.get("format", "md")))

    async def _event_speaker(self, params: dict) -> dict:
        if params.get("next"):
            return self.event_service.speaker_next()
        if params.get("name"):
            return self.event_service.speaker_switch(str(params["name"]))
        return self.event_service.speaker_status()

    # -- disclosure awareness (owner rule 2026-10-20) ------------------------
    async def _privacy_status(self, params: dict) -> dict:
        return {"company": self.disclosure.status()}

    async def _privacy_set(self, params: dict) -> dict:
        if "company" not in params:
            raise ValueError("privacy.set needs params.company (bool)")
        status = self.disclosure.set_company(bool(params["company"]),
                                             source="owner command")
        await self.broadcast({"event": "privacy.changed", "company": status})
        return {"company": status}

    async def _privacy_toggle(self, params: dict) -> dict:
        status = self.disclosure.toggle(source="owner command")
        await self.broadcast({"event": "privacy.changed", "company": status})
        return {"company": status}

    async def _guest_turn_normal(self, text: str, params: dict) -> dict:
        """A non-owner voice outside show-off: no memory, deflection in character.

        A guest turn is NOT part of the owner's conversation (BH-J1). Writing it
        there made the room's words her "user" history: visible in the console,
        fed back as context on the owner's next turn, and durable in SQLite.
        The guest audit trail belongs to `disclosure.log_guest`, not to §16.
        """
        channel = str(params.get("channel") or "voice")
        reply = self.disclosure.deflection(guest=True,
                                           action=is_instruction(text))
        decision = self.governor.decide(TurnContext(user_text=text))
        self.disclosure.log_guest("guest_turn", category="non-owner voice",
                                  chars=len(text))
        speech = await self._maybe_speak_reply(reply, params)
        await self.broadcast({"event": "conversation.message",
                              "conversation_id": None,
                              "channel": channel, "role": "guest"})
        return {
            "reply": reply, "speaker": "guest", "via": "guest-deflection",
            "channel": channel, "conversation_id": None,
            # A guest turn writes no conversation row (BH-J1), so there is no
            # causal message id to give — a declared null, not a missing field.
            "message_id": None, "user_message_id": None, "receipt": None,
            "model": None, "register": decision.register, "serious_gate": None,
            "mode": self.config.gemini_mode, "fixture": None,
            "speech": speech, "memory_closed": True, "withheld": None,
            "company": self.disclosure.status(),
        }

    # -- show-off (§19.3) ----------------------------------------------------
    async def _showoff_status(self, params: dict) -> dict:
        return {"showoff": self.showoff.status()}

    async def _showoff_enter(self, params: dict) -> dict:
        """Fail closed until entry is wired to daemon-captured live audio (I5)."""
        self._require_ipc_owner()
        raise ValueError(
            "refused: show-off entry has no daemon-side fresh-capture path; "
            "caller-supplied embedding, presence, source, and live-mic flags "
            "are not authentication")

    async def _showoff_exit(self, params: dict) -> dict:
        """The authenticated owner IPC action closes show-off; params do not."""
        self._require_ipc_owner()
        try:
            # The CLI/local owner action itself is the authenticated principal.
            # `reason`, command text, and embeddings are not caller authority.
            summary = self.showoff.exit_hotkey()
        except ShowoffError as exc:
            raise ValueError(str(exc)) from exc
        await self.broadcast({"event": "showoff.exited", "summary": summary})
        return {"showoff": self.showoff.status(), "summary": summary}

    async def _showoff_demo(self, params: dict) -> dict:
        if not self.showoff.active():
            raise ValueError("show-off mode is not on")
        if str(params.get("action") or "list") == "write":
            return self.showoff.demo_write(str(params.get("name") or "demo.txt"),
                                           str(params.get("content") or ""))
        return {"sandbox": str(self.showoff.sandbox_path()),
                "target": str(self.showoff.demo_target(
                    str(params.get("name") or "")))}

    async def _guest_turn(self, text: str, params: dict,
                          status: dict) -> dict:
        """A guest turn in show-off mode: conversation only, authority none."""
        channel = str(params.get("channel") or "voice")
        verdict = self.showoff.guest_turn(text)
        # Same boundary in show-off: the demo is not the owner's history
        # (BH-J1), and every guest turn leaves an audit row.
        self.disclosure.log_guest("guest_turn", category="show-off",
                                  chars=len(text))
        model = None
        if verdict.get("allowed"):
            prompt = self.showoff.build_guest_prompt(text)
            prompt, gen_config = build_chat_prompt(
                prompt, daemon_facts=(
                    clock_note(prompt)))
            connectivity = await self._connectivity_snapshot()
            if connectivity.is_offline:
                reply = ("I'm offline, so the demo is text-only right now — "
                         "the good answers are on hold.")
                via = "local"
            else:
                try:
                    result = await self._generate(
                        prompt, gen_config=gen_config,
                        purpose="housekeeping:guest_turn", is_user_turn=0)
                    checked = honest_reply(result.text, text)
                    if checked["changed"]:
                        self._log_reply_substitution(
                            reason="honesty:" + ",".join(checked["rules"]),
                            rule="honesty", original_len=len(result.text),
                            replacement=checked["text"], turn=text)
                    reply, model = checked["text"], result.model
                    via = "showoff"
                except TimeoutError:
                    # A stalled transport must not freeze the demo (BH-I12).
                    reply = ("That one stalled on the network. Ask me again in a "
                             "moment.")
                    via = "local-timeout-fallback"
                    model = None
        else:
            reply, via = verdict["reply"], "showoff-refusal"
        leak = self.disclosure.leak_in(reply, guest=True) if verdict.get("allowed") else None
        withheld = None
        if leak is not None:
            self.disclosure.log("leak_blocked", {
                "kind": leak["kind"], "why": leak["why"],
                "fact_id": leak.get("fact_id"), "channel": channel,
                "speaker": "guest", "context": "showoff"})
            withheld = {"kind": leak["kind"], "why": leak["why"],
                        "note": "the show-off reply named owner information"}
            reply, via = self.disclosure.deflection(guest=True), "withheld"
        speech = await self._maybe_speak_reply(reply, params)
        await self.broadcast({"event": "conversation.message",
                              "conversation_id": None,
                              "channel": channel, "role": "guest"})
        if verdict.get("exited"):
            await self.broadcast({"event": "showoff.exited",
                                  "summary": verdict.get("summary")})
        return {
            "reply": reply, "speaker": "guest", "via": via,
            "channel": channel, "conversation_id": None,
            "model": model, "register": "expressive-allowed",
            "showoff": verdict, "memory_closed": True,
            "speech": speech, "fixture": None, "withheld": withheld,
            "serious_gate": None, "mode": self.config.gemini_mode,
        }

    # -- Bug 8: every reply that is NOT delivered is recorded --------------------
    def _log_reply_substitution(self, *, reason: str,
                                original_len: int | None = None,
                                rule: str | None = None,
                                replacement: str | None = None,
                                turn: str | None = None) -> dict:
        """Record a generated reply being replaced or discarded (Bug 8).

        Silent replacement is how the canned-fallback bug hid behind a working
        ledger — the calls landed, the answers never reached the user. Every
        substitution carries WHY (validator rule hit / deadline kind), the
        original text length (None = the abandoned generation has not resolved
        yet; the late-completion record fills it in) and what stood in for it.
        Surfaced by `assist cost` and `status`.
        """
        record = {
            "ts": iso_now(),
            "reason": reason,
            "original_len": original_len,
            "rule": rule,
            "replacement_len": len(replacement or ""),
            "turn": (turn or "")[:60],
        }
        try:
            self.store.log_persona_event(
                record["ts"], "reply_substituted", json.dumps(record))
        except Exception:  # noqa: S110 - diagnostics never break the turn
            pass
        return record

    def _log_reply_late(self, *, original_len: int, turn: str | None = None) -> None:
        """Generation delivered after first-token deadline but within total.

        BUG 8b (2026-10-20 hardware): a blocking transport that completes at
        ~8s was logged as NOT delivered because the first-token callback never
        fired mid-generation. The reply WAS delivered; this record marks it
        late in the log without counting as a substitution (cost shows only
        NOT delivered)."""
        record = {
            "ts": iso_now(),
            "reason": "deadline:first_token:late_delivered",
            "original_len": original_len,
            "turn": (turn or "")[:60],
        }
        try:
            self.store.log_persona_event(
                record["ts"], "reply_late", json.dumps(record))
        except Exception:
            return

    def _reply_substitution_records(self, limit: int = 20) -> list[dict]:
        try:
            rows = self.store.list_persona_events(kind="reply_substituted",
                                                  limit=limit)
        except Exception:
            return []
        out = []
        for row in rows:
            try:
                detail = json.loads(row.get("detail") or "{}")
            except ValueError:
                detail = {"reason": "unreadable", "detail": row.get("detail")}
            detail["ts"] = row.get("ts")
            out.append(detail)
        return out

    async def _generate(self, prompt: str, *, gen_config=None, verify=None,
                        purpose: str = "user_turn", is_user_turn=True):
        """One bounded chat call. The test-double fallback lives here only.

        BUG F / Bug 8 (2026-10-20): the old single 4 s total bound cancelled
        the `asyncio.to_thread(...)` await — which does NOT stop the worker
        thread. Live chat now uses the SDK's native async HTTP stream, which is
        cancelled at the total deadline; only finite fixture/legacy transports
        retain the thread-backed compatibility path. Deadlines are split:

        * first-token deadline — a transport that has produced NOTHING by
          then is dead (streaming transports signal `on_first_token`; a
          non-streaming double counts only its completion as progress);
        * total bound — a generation that finishes in time is delivered
          verbatim; an unfinished live async request is cancelled at the bound.

        BUG 8b (2026-10-20 hardware): the real SDK transport never fires
        mid-generation, so the first-token deadline acted as a hard 5s total
        deadline for blocking transports. Fix: first-token deadline applies
        ONLY to streaming transports; blocking transports use the total bound
        alone, and a generation completing after the first-token deadline
        but within the total bound is DELIVERED (marked late, not substituted).

        A deadline raise is an actual failure (ChatTimeout with `.reason`),
        and any generation that completes after we gave up is logged as a
        discarded reply with its real text length — never silently lost.
        """
        first_token_s = min(float(self._chat_first_token_s),
                            float(self._chat_timeout_s))
        total_s = float(self._chat_timeout_s)
        deadline = time.monotonic() + total_s
        first_token = asyncio.Event()
        signalled = {"done": False}

        def _on_first_token() -> None:
            if not signalled["done"]:
                signalled["done"] = True
                first_token.set()

        base_kwargs = {"gen_config": gen_config, "verify": verify,
                       "purpose": purpose, "is_user_turn": is_user_turn,
                       "max_attempts": 2}   # REJECT-2: regenerate once, best attempt
        full_kwargs = {**base_kwargs, "on_first_token": _on_first_token}

        def run():
            # Older doubles predate on_first_token / max_attempts; retry with
            # fewer kwargs (BH-I12: one helper, one behaviour). A genuine
            # TypeError raised inside the client must surface.
            attempts = (full_kwargs, base_kwargs,
                        {"gen_config": gen_config}, {})
            for i, kwargs in enumerate(attempts):
                try:
                    return self.client.generate("chat", prompt, **kwargs)
                except TypeError as exc:
                    if "unexpected keyword" not in str(exc) or i == len(attempts) - 1:
                        raise
            raise AssertionError("unreachable")  # pragma: no cover

        async_generate = getattr(self.client, "generate_async", None)
        async_support = getattr(self.client, "supports_cancellable_async", None)
        use_async = callable(async_generate) and async_support is not False

        async def run_async():
            # The live SDK path is natively async: cancelling it closes the
            # request instead of abandoning a synchronous worker thread.
            attempts = ({**full_kwargs, "deadline": deadline}, full_kwargs,
                        base_kwargs, {"gen_config": gen_config}, {})
            for i, kwargs in enumerate(attempts):
                try:
                    return await async_generate("chat", prompt, **kwargs)
                except TypeError as exc:
                    if "unexpected keyword" not in str(exc) or i == len(attempts) - 1:
                        raise
            raise AssertionError("unreachable")  # pragma: no cover

        abandoned = {"flag": False, "reason": "first_token"}

        def _late_completion(done_task: asyncio.Task) -> None:
            # The generation we gave up on may still succeed in its thread.
            # Its text is the original that was replaced — record its length
            # so the discard is auditable (Bug 8).
            if not abandoned["flag"] or done_task.cancelled():
                return
            try:
                result = done_task.result()
                text = getattr(result, "text", "") or ""
            except Exception:
                return
            self._log_reply_substitution(
                reason=f"deadline:{abandoned['reason']}:late",
                original_len=len(text), replacement="",
                turn=prompt[-60:])

        generation = run_async() if use_async else asyncio.to_thread(run)
        task = self._track_task(asyncio.ensure_future(generation))
        task.add_done_callback(_late_completion)

        async def _await_generation(timeout: float):
            awaited = task if use_async else asyncio.shield(task)
            result = await asyncio.wait_for(awaited, timeout=timeout)
            if time.monotonic() >= deadline:
                raise TimeoutError("chat total deadline expired")
            return result

        progress = asyncio.ensure_future(first_token.wait())
        try:
            done, _pending = await asyncio.wait(
                {task, progress}, timeout=first_token_s,
                return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                if time.monotonic() >= deadline:
                    abandoned["flag"] = True
                    abandoned["reason"] = "total"
                    raise ChatTimeout("total", total_s)
                return task.result()      # success: delivered verbatim
            if progress in done:
                # Streaming: first token arrived within deadline — generous total.
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    return await _await_generation(remaining)
                except TimeoutError as exc:
                    abandoned["flag"] = True
                    abandoned["reason"] = "total"
                    raise ChatTimeout("total", total_s) from exc
            # Neither completed nor signaled within first-token deadline.
            # A legacy non-streaming transport is not dead just because it
            # missed the first-token threshold: it may still finish inside the
            # total bound and must be DELIVERED (marked late, not substituted).
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                abandoned["flag"] = True
                abandoned["reason"] = "first_token"
                raise ChatTimeout("first_token", first_token_s)
            try:
                result = await _await_generation(remaining)
                # Delivered late but within total — mark late, don't substitute.
                try:
                    text = getattr(result, "text", "") or ""
                    self._log_reply_late(original_len=len(text), turn=prompt[-60:])
                except Exception:
                    return result
                return result
            except TimeoutError as exc:
                abandoned["flag"] = True
                abandoned["reason"] = "total"
                raise ChatTimeout("total", total_s) from exc
        except TimeoutError as exc:
            # Already a ChatTimeout (first_token case with no remaining) — re-raise.
            if isinstance(exc, ChatTimeout):
                raise
            abandoned["flag"] = True
            abandoned["reason"] = "total"
            raise ChatTimeout("total", total_s) from exc
        finally:
            if not progress.done():
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
            if use_async and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if task.done():
                self._background_tasks.discard(task)

    async def _ask(self, params: dict) -> dict:
        """One request, timed: how long, how many model calls, any question back."""
        started, before = time.monotonic(), self.store.last_llm_call_id()
        result: dict = {}
        try:
            result = await self._answer_turn(params)
            return result
        finally:
            try:
                reply = str(result.get("reply") or "")
                self.store.log_task(
                    ts=iso_now(), message_id=result.get("user_message_id"),
                    via=result.get("via"), ms=(time.monotonic() - started) * 1000,
                    after_call=before, questions=int(reply.rstrip().endswith("?")),
                    ok=bool(reply) and result.get("via") not in (
                        "local-timeout-fallback", "local-no-path", "local-refused",
                        "local-rate-limited"))
            except Exception as exc:        # a lost log line must not lose the answer
                print(f"[assistd] task log failed: {exc}", flush=True)

    async def _answer_turn(self, turn: dict) -> dict:
        params = turn
        """Conversational turn on the §13.4 ladder: governor (local) →
        exact/grammar intents (local) → memory recall (local) → and only
        then the cheapest-first harness with assembled context (§17).
        Offline, that final rung becomes a durable queue entry instead of
        a network attempt. Any spoken form is local TTS only (§13.8)."""
        from .hotword import match_wake
        from .intents import route

        text = str(params.get("text", "")).strip()
        if not text:
            raise ValueError("ask needs params.text")
        # ADOPT-1 phrase hotword (start-anchored): the wake phrase ADDRESSES
        # her, it is not content. "Tiema, status" routes as "status" — a
        # local intent, zero Gemini calls. "Tiema" alone is a check-in.
        # Mid-sentence mentions never match (match_wake is start-anchored).
        wake = match_wake(text)
        route_text = wake.remainder if wake is not None else text
        request_method = self._ipc_method.get()
        # Channel is derived from the registered handler, never from a JSON
        # claim. A generic `ask` cannot turn itself into a console/owner path.
        channel = "console" if request_method == "console.say" else "voice"
        request_params = {"speak": bool(params.get("speak", False)),
                          "channel": channel}
        showoff_now = self.showoff.status()
        # Every turn while the public demo is active is a guest turn, including
        # console.say. Owner flags, speaker labels, and copied embeddings in the
        # request are not speaker evidence (I5); show-off only exposes its
        # explicit demo-safe allowlist.
        if showoff_now.get("active"):
            return await self._guest_turn(text, request_params, showoff_now)
        # The kernel-authenticated local owner is the default principal. A
        # caller may voluntarily downgrade its own turn to guest, but cannot
        # promote itself with `speaker=owner` or `owner_verified=True`.
        speaker_claim = str(params.get("speaker") or "").lower()
        speaker = ("guest" if speaker_claim in ("guest", "non-owner")
                   or params.get("owner_verified") is False else "owner")
        if speaker != "owner":
            return await self._guest_turn_normal(text, request_params)

        # The owner can tell her the room has company. That is awareness, not a
        # mode: nothing about voice, class mode or surfacing changes.
        unparsed_command = bool(params.get("unparsed_command"))
        # Hearing "I'm not alone" must lock in every mode. Unlocking from a
        # command-mode transcript that matched no command stays refused.
        company_command = detect_company_command(route_text)
        if unparsed_command and company_command is False:
            company_command = None
        if company_command is not None:
            self.disclosure.set_company(company_command, source="owner speech")

        prior_turns = turns_that_matter(
            self.sessions.history(limit=120).get("messages") or [], route_text,
            datetime.now().astimezone())
        recent_user = [str(m.get("text") or "") for m in prior_turns
                       if m.get("role") == "user"][-3:]
        decision = self.governor.decide(TurnContext(
            user_text=text, user_stressed=reads_heavy(text, *recent_user)))
        self.store.log_persona_event(
            iso_now(), "decision",
            json.dumps({"register": decision.register,
                        "serious_gate": decision.serious_gate,
                        "pushback": decision.pushback, "reason": decision.reason}))
        conversation_id = self.sessions.active_id(iso_now())
        user_row = self.sessions.append("user", text, channel=channel,
                                        ts=iso_now()) or {}

        reply, via, model, fixture = None, None, None, None
        if (company_command is None and not unparsed_command and self.desk.enabled
                and not params.get("errand") and not self.desk.expecting()):
            taught, route_text = await asyncio.to_thread(self._learn_from, route_text)
            if taught is not None:
                reply, via = taught, DESK_VIA
        #: Only what the microphone picked up can have been meant for someone else.
        from_mic = channel == "voice" and bool(params.get("session_id") or params.get("voice_confidence") is not None)
        in_kiswahili = also = None
        if reply is None and company_command is None and not unparsed_command and not params.get("errand"):
            from .kiswahili import english

            if (in_kiswahili := english(route_text)) is not None:
                route_text = in_kiswahili
            # "Is it going to rain, and what's 9 times 9": the sum is answered here, the rest goes on.
            halves = re.split(r"\s*,?\s+and\s+(?:also\s+)?", route_text)
            if len(halves) == 2 and all(len(h.split()) > 1 for h in halves):
                sums = [workings.solve(h) for h in halves]
                if (sums[0] is None) != (sums[1] is None) and workings.solve(route_text) is None:
                    also, route_text = (sums[0], halves[1]) if sums[1] is None else (sums[1], halves[0])
        receipt = None          # set only by a local intent that produces one
        queued_job_id = None
        connectivity = await self._connectivity_snapshot()
        if company_command is not None:
            # An awareness command answers locally and never reaches a model.
            reply = ("Noted — company present. Secrets and private plans stay "
                     "unsaid; habits and ordinary memory are still fine."
                     if company_command else
                     "Noted — alone again. Secrets and private plans are back "
                     "on the table.")
            via = "local-awareness"
        intent = (None if company_command is not None or unparsed_command or reply is not None
                  or bool(params.get("errand"))
                  else route(route_text))
        # J3: a MUTATING voice intent must clear the command floor (0.85) until
        # the owner rules otherwise. The confidence rides in from the dictation
        # session; a typed turn carries none because it was not heard.
        voice_confidence = params.get("voice_confidence")
        if intent is not None and voice_confidence is not None:
            from .asr import voice_command_allowed

            allowed, why = voice_command_allowed(intent.kind, voice_confidence,
                                                 self.config)
            if not allowed:
                log_event("command.floor", level="warn",
                          session_id=str(params.get("session_id") or ""),
                          verdict="refused",
                          detail=f"intent={intent.kind}; {why}")
                reply, via = (f"Not run: {why}. Say it again, or type it.", 
                              "local-refused")
                intent = None
        # Words on the screen come before the older rules, which know only buttons
        # and gave up on "circle for me the text blueprint on this page".
        if (company_command is None and reply is None and speaker == "owner" and self.desk.enabled
                and not unparsed_command and not params.get("errand")
                and (intent is None or intent.kind in ("point", "where", "search"))):
            shown = await self._show_for(route_text)
            if shown is not None:
                (reply, via, model), intent = shown, None
        if intent is not None and intent.kind in ("time", "date"):
            # Clock questions are trusted, read-only facts. Resolve them from
            # the OS clock in its system-local timezone; never send them to a
            # provider or charge the model ledger.
            local_now = datetime.now().astimezone()
            if intent.kind == "time":
                hour = local_now.strftime("%I").lstrip("0") or "12"
                reply = f"It's {hour}:{local_now:%M} {local_now:%p}."
            else:
                day = local_now.strftime("%d").lstrip("0") or "0"
                reply = (f"Today is {local_now:%A}, {local_now:%B} {day}, "
                         f"{local_now:%Y}.")
            via = "local-clock"
        elif intent is not None:
            reply, via, receipt = await self._run_intent(intent)
        if reply is None and intent is None and not unparsed_command and not params.get("errand"):
            from .intents import about_herself

            reply = about_herself(route_text, helper.account_name()) or self._first_asked(route_text) or await self._private_for(route_text)
            via = DESK_VIA if reply is not None else via
        if (reply is None and wake is not None and wake.is_checkin
                and not unparsed_command):
            # "Tiema" / "hey Tiema" alone: a check-in. The settled terse line
            # IS the turn-aware answer — zero Gemini calls (ADOPT-1).
            reply, via = checkin_reply(), "local-hotword-checkin"

        if reply is None and speaker == "owner" and not params.get("errand"):
            from .phone_line import held_request

            asked, answer = held_request(route_text, self.store)
            answer = answer or await self._for_guests(route_text)
            if answer:
                reply, via = answer, DESK_VIA
            route_text = asked or route_text
        if (reply is None and speaker == "owner" and self.helper.ready()
                and not unparsed_command and not params.get("errand") and not self.desk.expecting()):
            job = await self._job_for(route_text, prior_turns, offline=connectivity.is_offline)
            if job is not None:
                reply, via, model = job

        if (reply is None and speaker == "owner" and self.desk.enabled and not params.get("errand")
                and not unparsed_command and _BRIEF_NOW.match(route_text)):
            if self.disclosure.company():
                reply, via = "Your brief is private. Ask me when we're alone.", DESK_VIA
            else:
                reply, via = await self._brief(offline=connectivity.is_offline), "gemini-file"

        # Things nothing in this build can do are answered here, not improvised
        # by a model that would say "Done." (honesty.py). A question about the
        # calendar still goes on when a stored fact may hold the answer.
        if reply is None and not params.get("errand"):
            # "Open YouTube and play me something" is no app of that name. Rules that
            # recognise the verb but not the thing ask her to think before giving up.
            steps = [] if self.desk.expecting() else await asyncio.to_thread(self.desk.parse, route_text) or []
            if (any(step.kind == "unknown" for step in steps) and speaker == "owner" and not unparsed_command
                    and (thought := await self._pick_for(
                        route_text, prior_turns, offline=connectivity.is_offline, surely=True)) is not None):
                reply, via, model = thought
                log_event("tooluse.rescued", detail="unknown")
        if reply is None and not params.get("errand"):
            done = await asyncio.to_thread(self.desk.handle, route_text)
            if done is not None:
                reply, via = done.text, DESK_VIA
        if reply is None and not params.get("errand"):
            if (worked := workings.solve(route_text)) is not None:
                reply, via = worked, "local-workings"
        if (reply is None and speaker == "owner" and not unparsed_command and not params.get("errand")
                and not connectivity.is_offline and (asked := self._quick_fact(route_text)) is not None):
            reply, via = await self._look_up(asked), "web-lookup"
        if reply is None and self.desk.enabled and not params.get("errand"):
            read = await self._read_for(route_text, offline=connectivity.is_offline)
            if read is None:
                read = await self._drive_for(route_text, offline=connectivity.is_offline)
            if read is None and speaker == "owner" and not unparsed_command:
                read = await self._pick_for(route_text, prior_turns,
                                            offline=connectivity.is_offline)
            if read is not None:
                reply, via, model = read
        refusal = (no_path_request(route_text, able=self._desk_areas())
                   if reply is None and not params.get("errand") else None)
        if refusal is not None and refusal.whole and not (
                refusal.area == "calendar" and any(
                    h.source == "fact" for h in await asyncio.to_thread(
                        self.memory.recall, route_text))):
            reply, via = refusal.reply, "local-no-path"

        errand_started = None
        if reply is None and not unparsed_command:
            from .errand import is_errand_instruction

            wants_errand = bool(params.get("errand")) or is_errand_instruction(route_text)
            if (wants_errand and self.desk.enabled and not params.get("errand")
                    and not params.get("roots") and not self.config.discovery_roots()):
                # With nowhere allowed to look it would "complete" having read nothing.
                wants_errand = False
                reply, via = ("I couldn't tell which file you mean. Which one?", DESK_VIA)
            if wants_errand:
                errand_started = self.errands.start(
                    route_text,
                    roots=params.get("roots"),
                    budget=params.get("budget"),
                    conversation_id=conversation_id,
                    use_llm=not connectivity.is_offline,
                )
                reply = (
                    f"Started bounded errand #{errand_started['errand_id']} (read-only). "
                    f"Inspect with `assist errand status {errand_started['errand_id']}` "
                    f"or cancel with `assist errand cancel {errand_started['errand_id']}`."
                )
                via = "errand"
                receipt = errand_started

        if reply is None:
            unparsed_command = bool(params.get("unparsed_command"))
            # Rung 5/6: assemble the exact context the cheap model needs.
            # A command-mode transcript that matched no local grammar is NOT
            # a local ack case: request a direct, model-generated clarification.
            hits = ([] if unparsed_command else
                    await asyncio.to_thread(self.memory.recall, route_text))
            public_demo = bool(self.showoff.status().get("active"))
            restricted = (self.disclosure.company() or public_demo
                          or speaker != "owner")
            kept = self.disclosure.filter_hits(
                hits, guest=(speaker != "owner" or public_demo))
            context = "\n".join(f"- [{h.source} {h.ref}] {h.prompt_text()}" for h in kept)
            history_lines = ""
            receipts = "\n".join(
                str(m.get("text") or "") for m in prior_turns
                if m.get("role") == "assistant"
                and str(m.get("via") or "") in ("local-intent", "errand"))
            if prior_turns:
                # An old invented "Set for seven." must not come back as
                # evidence that something was set.
                honest_turns = [
                    m for i, m in enumerate(prior_turns)
                    if str(m.get("via") or "") != DESK_VIA      # file names stay here
                    and not (self.desk.enabled and m.get("role") == "assistant"
                             and tooluse.denies(str(m.get("text") or "")))
                    and (m.get("role") != "assistant"
                    or not str(m.get("via") or "").startswith("gemini")
                    or not honest_reply(
                        str(m.get("text") or ""),
                        str(prior_turns[i - 1].get("text") or "") if i else "",
                        receipts=receipts)["changed"])
                ]
                safe_turns = [
                    m for m in honest_turns[-12:]
                    if m.get("text") and (
                        not restricted
                        or self.disclosure.leak_in(
                            str(m["text"]),
                            guest=(speaker != "owner" or public_demo),
                            company=(self.disclosure.company() or public_demo)) is None
                    )
                ]
                if safe_turns:
                    history_lines = "\n".join(
                        f"- {'(' + m['when'] + ') ' if m.get('when') else ''}"
                        f"{m['role']}: {m['text']}" for m in safe_turns
                    )
            # Build user-facing prompt body (context + history + user text).
            # route_text: the wake phrase addresses her and is stripped before
            # the model sees the turn ("Tiema, …" is not content).
            body = route_text
            if unparsed_command:
                body = (
                    "This is a real voice transcript, but it did not match any "
                    "recognized local task. Respond in one plain, direct sentence "
                    "that acknowledges the words and asks the user to say the "
                    "intended task again. Do not greet, thank, reassure, offer "
                    "general help, or invent a task.\n\n"
                    f"Voice transcript: {route_text}"
                )
            if not unparsed_command and history_lines and context:
                body = (f"Context from the user's local memory/index "
                          f"(cite paths plainly):\n{context}\n\n"
                          f"Recent conversation in this session:\n{history_lines}\n\n"
                          f"User: {route_text}")
            elif not unparsed_command and context:
                body = (f"Context from the user's local memory/index "
                          f"(cite paths plainly):\n{context}\n\nUser: {route_text}")
            elif not unparsed_command and history_lines:
                body = (f"Recent conversation in this session:\n{history_lines}\n\n"
                          f"User: {route_text}")
            # System prompt carries the persona governor: no roleplay, terse, no asterisks
            disclosure_note = (self.disclosure.prompt_note(
                guest=(speaker != "owner" or public_demo))
                if restricted else None)
            wit = (not decision.serious_gate and not unparsed_command
                   and wit_allowed(route_text, self._plain_replies))
            self._plain_replies = 0 if wit else self._plain_replies + 1
            character = None if unparsed_command else character_note(self.governor.profile, decision, wit=wit,
                                           game=in_game(route_text, history_lines))
            if character and not decision.serious_gate and (set_to := manner(self.governor.candour, self.governor.verbosity)):
                character += "\n\n" + set_to
            if character and speaker == "owner" and not restricted:
                known = await asyncio.to_thread(self.knows.note, route_text, serious=bool(decision.serious_gate))
                rules = self.learned.rules()
                character = "\n\n".join(filter(None, (character, known, rules and (
                    "WHAT THEY TOLD YOU ABOUT HOW THEY LIKE THINGS. This comes before any other note on style; "
                    f"where two disagree, the later one counts:\n{rules}"), _FOR_WHOM if from_mic else "")))
            full_prompt, gen_config = build_chat_prompt(
                body, decision=decision, restricted=restricted,
                disclosure_note=disclosure_note,
                limits_note=limits_note(self._desk_areas() | ({"live info"} if self._receptionist.brains and self.config.gemini_mode == "live" else set())),
                character=character,
                daemon_facts=(
                    clock_note(route_text)))
            if needs_working_out(route_text):
                gen_config = {**gen_config, "thinking_config": {"thinking_level": "medium"}}
            # For offline we still queue the full prompt (system + body) so
            # replay on reconnect is faithful
            if connectivity.is_offline:
                queued_job_id = self.cloud_queue.enqueue_chat(
                    text, full_prompt, conversation_id)
                reply = (f"Offline — that needs Gemini, so I queued it durably "
                         f"(job #{queued_job_id}). It will drain on reconnect.")
                via = "local-queue"
            else:
                # Verify that the reply respects delivery spec: no asterisk
                # narration, terse for simple turns. A rejection is regenerated
                # ONCE (max_attempts=2), and the best attempt is DELIVERED —
                # never silently binned (REJECT-2 / Bug 8). Every rejection is
                # logged with the rule that hit, so a substitution is auditable.
                def _verify(reply_text: str) -> bool:
                    rule = chat_reply_violation(reply_text,
                                                original_user_text=route_text)
                    if rule is not None:
                        self._log_reply_substitution(
                            reason=f"validator:{rule}", rule=rule,
                            original_len=len(reply_text), replacement="",
                            turn=route_text)
                    return rule is None

                # Bounded Live work: first-token deadline for a dead transport,
                # generous total bound for one that started (BUG F / Bug 8).
                try:
                    result = await self._while_connected(self._generate(
                        full_prompt, gen_config=gen_config, verify=_verify,
                        purpose="user_turn", is_user_turn=True))
                    reply, via, model, fixture = (without_filler(result.text), "gemini",
                                                  result.model, result.fixture)
                    if reply:
                        self.mode_manager.observe_success("gemini")
                except CutOff:
                    log_event("reply.cut_off", level="warn", verdict="internet gone")
                    reply = "The internet dropped before I could answer. Ask me again when it's back."
                    if self.desk.enabled:
                        reply += " Files, sound and reminders still work."
                    via, model, fixture = "local-timeout-fallback", None, None
                except TimeoutError as exc:
                    # A timed-out turn gets a TURN-AWARE fallback (Bug 8): it
                    # must never answer a different question than the one
                    # asked. The substitution is logged with the deadline kind.
                    reply = timeout_fallback_reply(route_text)
                    via = "local-timeout-fallback"
                    model = None
                    fixture = None
                    self._log_reply_substitution(
                        reason=f"deadline:{getattr(exc, 'reason', 'total')}",
                        original_len=None, replacement=reply, turn=route_text)
                    await self.broadcast({"event": "live.timeout", "text": text[:40]})
                except RateLimitError as exc:
                    # Said, not raised: a raw 429 is silence to someone talking.
                    log_event("reply.rate_limited", level="warn", verdict="refused",
                              detail=str(exc)[:200])
                    reply = ("Gemini's free limit is used up for the moment, so I can't "
                             "answer that one. Try again in a minute.")
                    if self.desk.enabled:
                        reply += " Files, sound and reminders still work."
                    via = "local-rate-limited"
                if channel == "voice" and re.fullmatch(r"\W*not for me\W*", str(reply or ""), re.IGNORECASE):
                    log_event("reply.not_for_her")
                    if not from_mic or re.search(r"\b(?:tiema|elaria)\b", str(params.get("text") or ""), re.IGNORECASE):
                        reply, via, model = "I didn't catch that. Say it again?", "local-not-caught", None
                    else:
                        reply, via, model = "(That wasn't for me, so I kept quiet.)", "local-not-for-her", None
                        params = {**params, "speak": False}
                if unparsed_command and reply is not None:
                    via = "gemini-unparsed-command"
                # Bug 8: a successful generation is delivered VERBATIM — but an
                # empty one is a failure, not a reply. Fall back turn-aware.
                if reply is not None and not str(reply).strip():
                    self._log_reply_substitution(
                        reason="empty-generation", original_len=0,
                        replacement="", turn=route_text)
                    reply = timeout_fallback_reply(route_text)
                    via = "local-timeout-fallback"
                if (model is not None and speaker == "owner" and self.desk.enabled
                        and not unparsed_command and not params.get("errand")):
                    rescued = await self._do_instead(reply, route_text)
                    if rescued is not None:
                        reply, via, _ = rescued
                        model = None        # what is said now is her own receipt
                if (model is not None and speaker == "owner" and not unparsed_command and not params.get("errand")
                        and lookup.offered(reply, route_text) and self._quick_fact("look up " + route_text) is not None):
                    # "You can ask me to look it up": they just did.
                    found = await self._look_up(route_text)
                    if self._looked_up[0] > time.monotonic() - 1:
                        reply, via, model = found, "web-lookup", None
                if (model is not None and speaker == "owner"
                        and (better := undersold(reply, self._desk_areas())) is not None):
                    self._log_reply_substitution(reason="honesty:undersold", rule="honesty", original_len=len(reply),
                                                 replacement=better, turn=route_text)
                    reply, via, model = better, "gemini-corrected", None
                if model is not None and via != "local-timeout-fallback":
                    checked = honest_reply(
                        reply, route_text, context=f"{context}\n{history_lines}",
                        receipts=receipts)
                    if checked["changed"]:
                        self._log_reply_substitution(
                            reason="honesty:" + ",".join(checked["rules"]),
                            rule="honesty", original_len=len(reply),
                            replacement=checked["text"], turn=route_text)
                        reply = checked["text"]
                        via = "gemini-corrected"
                    if (refusal is not None
                            and refusal.reply not in reply
                            and not denies(reply, refusal.area)):
                        reply = f"{reply.rstrip()} {refusal.reply}"

        if in_kiswahili is not None and reply:
            from .kiswahili import back

            reply = back(reply)
        if also and reply:
            reply = f"{reply.rstrip()} And the sum is {also}"
        # The outgoing guard: a model that ignores the prompt still cannot read a
        # stored secret, plan or owner fact back to the room.
        public_demo = bool(self.showoff.status().get("active"))
        leak = self.disclosure.leak_in(
            reply, guest=(speaker != "owner" or public_demo),
            company=(self.disclosure.company() or public_demo))
        withheld = None
        if leak is not None:
            self.disclosure.log("leak_blocked", {
                "kind": leak["kind"], "why": leak["why"],
                "fact_id": leak.get("fact_id"), "channel": channel,
                "speaker": speaker})
            withheld = {"kind": leak["kind"], "why": leak["why"],
                        "note": "the reply named something she may not say aloud"}
            if speaker != "owner":
                reply = self.disclosure.deflection(guest=True)
            else:
                reply = (f"{self.disclosure.deflection(guest=False)} "
                         "Ask me again when we're alone and I'll tell you plainly.")
            via = "withheld"

        # Persist before any speech: a completed turn with hung caller is a failure (BUG1)
        assistant_row = self.sessions.append("assistant", reply, channel=channel,
                                             via=via, ts=iso_now()) or {}
        # Broadcast without blocking the IPC response (BUG1/BUG4: prune only on real disconnect)
        # We await the quick write; drain is background with timeout
        await self.broadcast({"event": "conversation.message",
                              "conversation_id": conversation_id,
                              "message_id": assistant_row.get("message_id"),
                              "channel": channel, "role": "assistant"})
        # Speech is async after response: return promptly, synthesize in background (BUG1)
        # This bounds Live work and prevents console.say hanging on slow TTS
        speech = await self._maybe_speak_reply(
            aloud(reply) if via in (DESK_VIA, "gemini-file") else reply, params)
        if params.get("reaction"):
            self.governor.note_user_reaction(str(params["reaction"]))
            self._save_relationship_state()
        if via != "web-lookup":         # "who scored?" leans only on the turn before it
            self._looked_up = (-1e9, "")
        return {
            "reply": reply,
            "channel": channel,
            "conversation_id": conversation_id,
            # This turn's own rows, from the writes themselves (not a later
            # history sample: another caller can append after this returns).
            "message_id": assistant_row.get("message_id"),
            "user_message_id": user_row.get("message_id"),
            # The producer's structured result where one exists — remember and
            # forget today. None means "this turn produced no such receipt",
            # never "no effect": use the refusals/via for that.
            "receipt": receipt,
            "via": via,  # local-intent | local-memory | local-queue | gemini
            "model": model,
            "register": decision.register,
            "serious_gate": decision.serious_gate,
            "mode": self.config.gemini_mode,
            "fixture": fixture,
            "connectivity": connectivity.as_dict(),
            "queued_job_id": queued_job_id,
            "errand_id": (errand_started["errand_id"]
                          if errand_started is not None else None),
            "errand": errand_started,
            "speech": speech,
            "speaker": speaker,
            "company": self.disclosure.status(),
            "withheld": withheld,
        }

    # -- owner-only Phase-0 REACH ----------------------------------------------
    async def _reach_direct(self, params: dict, channel: str) -> dict:
        from .reach.service import attributed_excerpt

        self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("REACH is disabled during show-off mode")
        url = params.get("url")
        if not isinstance(url, str) or not url.strip() or len(url) > 4096:
            raise ValueError("reach needs params.url (an HTTPS URL, at most 4096 characters)")
        result = await self.reach.fetch(url, channel=channel)
        reply = {"ok": result.ok, "channel": channel, "terminal": result.terminal.value,
                 "message": result.plain_message, "action_id": result.action_id}
        if result.doc is not None:
            reply["summary"] = attributed_excerpt(result.doc)
            if self.reach.interests:
                try:
                    self._reach_interest_gate.evaluate(result.doc, interests=self.reach.interests,
                                                       initiative=self.initiative)
                except InitiativeError:
                    pass  # a reason/presence/retirement refusal does not change the fetch
        return reply

    async def _reach_fetch(self, params: dict) -> dict:
        return await self._reach_direct(params, "web")

    async def _reach_news(self, params: dict) -> dict:
        return await self._reach_direct(params, "news")

    async def _reach_github(self, params: dict) -> dict:
        return await self._reach_direct(params, "github")

    async def _reach_status(self, params: dict) -> dict:
        self._require_ipc_owner()
        return await asyncio.to_thread(self.reach.status)

    # -- bounded async read-errands (GAP-1) ----------------------------------
    async def _errand_start(self, params: dict) -> dict:
        """Start a bounded read-only async errand for the authenticated owner (I5)."""
        self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("errands are disabled during show-off mode")
        instruction = str(params.get("instruction") or params.get("text") or "").strip()
        if not instruction:
            raise ValueError("errand.start needs params.instruction")
        connectivity = await self._connectivity_snapshot()
        use_llm = bool(params.get("use_llm", not connectivity.is_offline))
        roots = params.get("roots")
        if roots is not None and not isinstance(roots, list):
            raise ValueError("errand.start params.roots must be a list of paths")
        budget = params.get("budget")
        if budget is not None and not isinstance(budget, dict):
            raise ValueError("errand.start params.budget must be a mapping")
        custom_plan = params.get("plan")
        if custom_plan is not None and not isinstance(custom_plan, list):
            raise ValueError("errand.start params.plan must be a list of steps")
        from .errand import parse_point_instruction
        if (custom_plan is None and parse_point_instruction(instruction) is None
                and not self.errands._resolve_roots(roots)):
            # It used to run, look nowhere and report "completed".
            raise ValueError("no folders to look in: add --root, for example "
                             "assist errand start --root ~/Documents \"...\"")
        started = self.errands.start(
            instruction,
            roots=roots,
            budget=budget,
            conversation_id=self.sessions.active_id(iso_now()),
            custom_plan=custom_plan,
            use_llm=use_llm,
        )
        return started

    async def _errand_status(self, params: dict) -> dict:
        if "errand_id" not in params or params["errand_id"] is None:
            raise ValueError("errand.status needs params.errand_id")
        errand_id = _int_param(params, "errand_id")
        return self.errands.inspect(errand_id)

    async def _errand_list(self, params: dict) -> dict:
        status = params.get("status")
        limit = (
            _int_param(params, "limit")
            if params.get("limit") is not None else 20
        )
        return {"errands": self.errands.list_errands(status=status, limit=limit)}

    async def _errand_cancel(self, params: dict) -> dict:
        principal = self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("errand cancellation requires the owner outside show-off")
        if "errand_id" not in params or params["errand_id"] is None:
            raise ValueError("errand.cancel needs params.errand_id")
        errand_id = _int_param(params, "errand_id")
        return await self.errands.cancel(
            errand_id, cancelled_by=f"owner-ipc uid={principal.uid} pid={principal.pid}")

    async def _errand_answer(self, params: dict) -> dict:
        """GAP-6 owner resolution seam: answer/confirm/amend/reject a paused question."""
        principal = self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("errand answers require the owner outside show-off")
        if "errand_id" not in params or params["errand_id"] is None:
            raise ValueError("errand.answer needs params.errand_id")
        errand_id = _int_param(params, "errand_id")
        question_id = (
            _int_param(params, "question_id")
            if params.get("question_id") is not None else None
        )
        decision = str(params.get("decision") or "confirm").strip().lower()
        answer_text = str(params.get("answer_text") or params.get("text") or "").strip()
        return await self.errands.answer(
            errand_id,
            question_id=question_id,
            decision=decision,
            answer_text=answer_text,
            owner_uid=principal.uid,
        )

    # -- read-only discovery & bounded streaming (GAP-2 / GAP-3) -------------
    def _discovery_policy(self):
        from .discovery import Policy

        kwargs = (
            self.config.discovery_policy_kwargs()
            if hasattr(self.config, "discovery_policy_kwargs") else {}
        )
        return Policy.from_config(
            self.config,
            include_archives=bool(kwargs.get("include_archives", True)),
            max_entries=int(kwargs.get("max_entries", 50_000)),
            max_depth=int(kwargs.get("max_depth", 32)),
        )

    def _stream_limits(self) -> dict:
        return (
            self.config.stream_limits()
            if hasattr(self.config, "stream_limits") else {}
        )

    async def _fs_locate(self, params: dict) -> dict:
        """Metadata-first read-only discovery (GAP-2). Reads zero file content."""
        from .discovery import locate

        self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("discovery is disabled during show-off mode")
        terms = params.get("terms")
        if isinstance(terms, str):
            terms = [t for t in terms.replace(",", " ").split() if t]
        if terms is not None and not isinstance(terms, list):
            raise ValueError("fs.locate params.terms must be a string or list")
        roots = params.get("roots")
        if roots is not None and not isinstance(roots, list):
            raise ValueError("fs.locate params.roots must be a list of paths")
        # Configured [discovery] roots are the ceiling: caller-supplied roots
        # may narrow them, never widen them (BUG-A2).
        scope_roots = narrow_roots(roots, configured_discovery_roots(self.config))
        policy = self._discovery_policy()
        if roots is not None:
            from dataclasses import replace

            policy = replace(policy, roots=tuple(scope_roots))
        exts = params.get("exts")
        if exts is not None and not isinstance(exts, list):
            raise ValueError("fs.locate params.exts must be a list")
        limit = params.get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("fs.locate params.limit must be a positive integer")

        def _optional_number(name: str):
            value = params.get(name)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"fs.locate params.{name} must be a number")
            return value

        result = await asyncio.to_thread(
            locate, policy, terms or [],
            store=(self.store if self.config.discovery_policy_kwargs()["search_index"] else None),
            exts=exts,
            name_glob=params.get("name_glob"),
            min_size=_optional_number("min_size"),
            max_size=_optional_number("max_size"),
            modified_after=_optional_number("modified_after"),
            modified_before=_optional_number("modified_before"),
            include_archive_members=params.get("include_archive_members", True) is not False,
            limit=limit,
        )
        payload = result.as_dict()
        payload["roots"] = list(policy.roots)
        payload["note"] = (
            "read-only discovery: no file content was read, nothing was "
            "written, moved or extracted; protected paths were pruned")
        return payload

    async def _file_inspect(self, params: dict) -> dict:
        """Structural skeleton of a file or archive member (GAP-3). Zero tokens."""
        from .streamread import StreamError, inspect

        self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("file reads are disabled during show-off mode")
        target = params.get("target") or params.get("path")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("file.inspect needs params.target")
        scope_roots = configured_discovery_roots(self.config)
        require_within_roots(target, scope_roots)
        limits = self._stream_limits()
        try:
            result = await asyncio.to_thread(
                inspect,
                target,
                protected=list(self.config.section("policy").get("protected") or []),
                never_send_roots=[
                    str(Path(p).expanduser())
                    for p in (self.config.section("privacy").get("never_send_to_cloud") or [])
                ],
                redact=bool(limits.get("redact_sensitive", True)),
            )
        except StreamError as exc:
            raise ValueError(str(exc)) from exc
        # IF-6: journal the skeleton's provenance — digests/sizes/shapes only.
        journal = getattr(self, "safety_journal", None)
        if journal is not None:
            journal.note_untrusted_input(
                target,
                actor="discovery",
                correlation_id=f"file.inspect:{str(result.digest or '')[:12]}",
                detail={
                    "digest_prefix": str(result.digest or "")[:12],
                    "size": result.size,
                    "format": result.format,
                    "parse_error": result.parse_error,
                    "never_send": result.never_send,
                    "trusted": False,
                },
            )
        return result.as_dict()

    async def _file_read(self, params: dict) -> dict:
        """One bounded, record-aligned window of a file or archive member."""
        from .streamread import StreamError, read_window

        self._require_ipc_owner()
        if self.showoff.status().get("active"):
            raise PermissionError("file reads are disabled during show-off mode")
        target = params.get("target") or params.get("path")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("file.read needs params.target")
        scope_roots = configured_discovery_roots(self.config)
        require_within_roots(target, scope_roots)
        cursor = params.get("cursor")
        if cursor is not None and not isinstance(cursor, dict):
            raise ValueError("file.read params.cursor must be the previous next_cursor")
        byte_budget = params.get("byte_budget")
        if byte_budget is not None and (
            isinstance(byte_budget, bool) or not isinstance(byte_budget, int)
            or byte_budget < 256
        ):
            raise ValueError("file.read params.byte_budget must be an integer >= 256")
        limits = self._stream_limits()
        budget = min(
            int(byte_budget or limits.get("byte_budget", 65_536)),
            max(65_536, int(limits.get("max_bytes_per_file", 8_388_608))),
        )
        try:
            window = await asyncio.to_thread(
                read_window,
                target,
                cursor,
                byte_budget=budget,
                record_limit=int(limits.get("record_limit", 200)),
                projection=params.get("projection"),
                redact=(
                    bool(limits.get("redact_sensitive", True))
                    if params.get("redact") is None else bool(params.get("redact"))
                ),
                protected=list(self.config.section("policy").get("protected") or []),
                never_send_roots=[
                    str(Path(p).expanduser())
                    for p in (self.config.section("privacy").get("never_send_to_cloud") or [])
                ],
            )
        except StreamError as exc:
            raise ValueError(str(exc)) from exc
        # IF-6: journal that untrusted bytes were seen — provenance and length
        # only, never the bytes themselves.
        journal = getattr(self, "safety_journal", None)
        if journal is not None:
            journal.note_untrusted_input(
                window.target,
                actor="discovery",
                correlation_id=f"file.read:{window.byte_start}",
                detail={
                    "digest_prefix": window.digest[:12],
                    "byte_start": window.byte_start,
                    "byte_end": window.byte_end,
                    "records": window.records,
                    "never_send": window.never_send,
                    "trusted": False,
                },
            )
        return window.as_dict()

    async def _run_intent(self, intent) -> tuple[str | None, str, dict | None]:
        """Execute a local intent.

        Returns `(reply, via, receipt)`: `(None, ...)` falls through to the
        model, and `receipt` is the producer's own structured result where one
        exists (remember/forget today) — never a reconstruction of it.
        """
        if intent.kind == "halt":
            await self._halt({})
            return ("Halted. Nothing will move until you say resume.", "local-intent", None)
        if intent.kind == "status":
            status = await self._status({})
            return ((f"Running ({status['mode']}), connectivity "
                    f"{status['connectivity_mode']}, gemini mode "
                    f"{status['gemini_mode']}, uptime {status['uptime_s']:.0f}s."),
                    "local-intent", None)
        if intent.kind in ("mode_offline", "mode_online", "mode_auto"):
            value = intent.kind.rsplit("_", 1)[1]
            result = await self._mode_set({"mode": value})
            connectivity = result["connectivity"]
            suffix = " Switch parked until this session finishes." if connectivity["switch_parked"] else ""
            return (f"Connectivity preference: {value}; effective {connectivity['effective_mode']}.{suffix}",
                    "local-intent", None)
        if intent.kind == "queue_status":
            counts = self.store.cloud_job_counts()
            detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty"
            return (f"Cloud queue: {detail}.", "local-intent", None)
        if intent.kind == "queue_drain":
            result = await self._queue_drain({})
            return (result["summary"], "local-intent", None)
        if intent.kind == "cost":
            from .cost import format_cost_report

            data = await self._cost({})
            return (format_cost_report(data["month"], data["today"],
                                       data["quota"], data["tier"]), "local-intent", None)
        if intent.kind == "remember" and intent.argument:
            receipt = await self._memory_remember({"text": intent.argument})
            self._last_fact = receipt["fact_id"]
            named_fact = f"Got it, I'll remember: {intent.argument.strip().rstrip('.')}."
            if re.match(r"to\s+\w", intent.argument, re.IGNORECASE):
                # "Remember to call mum" expects a nudge that will never come.
                named_fact += " If you want a nudge, say \"remind me\" and when."
            return (named_fact, "local-intent",
                    {"receipt": "remember", **receipt})
        if intent.kind == "forget" and intent.argument:
            before = {int(f["id"]): f["text"] for f in self.store.list_facts()}
            receipt = await self._memory_forget({"topic": intent.argument})
            if receipt["fact_ids"]:
                gone = [str(before.get(i) or "").strip(" .") for i in receipt["fact_ids"]]
                reply = f"Forgotten: {'; '.join(filter(None, gone[:4])) or 'that'}" + (f"; and {len(gone) - 4} more." if len(gone) > 4 else ".")
            else:
                reply = "I had nothing saved about that, so there was nothing to forget."
            return (reply, "local-intent", {"receipt": "forget", **receipt})
        if intent.kind == "where":
            answer = await asyncio.to_thread(self.memory.answer_where, intent.argument)
            if answer:
                return (answer, "local-memory", None)
            return (None, "local-memory", None)  # weak recall: escalate, never bluff
        if intent.kind == "search" and intent.argument:
            hits = await asyncio.to_thread(self.memory.recall, intent.argument)
            if hits:
                lines = [f"- [{h.source}] {h.ref}: {h.text[:100]}" for h in hits]
                return ("Local matches:\n" + "\n".join(lines), "local-memory", None)
            return (None, "local-memory", None)
        if intent.kind == "undo" and not intent.argument:
            # Only the thing just done; anything older has to be named.
            made = await asyncio.to_thread(self.desk.take_back)
            return (made.text if made else "Undo what? Right after I rename, move or delete a file I can put it back. "
                    "I can also cancel a reminder if you name it."), "local-intent", None
        if intent.kind == "undo":
            result = await self._undo({"since": intent.argument} if intent.argument else {})
            return ((f"Undone {result['undone']} op(s); "
                    f"{len(result['problems'])} problem(s)."), "local-intent", None)
        if intent.kind == "organise":
            # Plans are cheap and write-free to BUILD — do that, then talk.
            started = await self._plan_build({})
            ids = ", ".join(f"#{s['plan_id']}" for s in started["started"])
            return ((f"Shadow plan(s) {ids} building — nothing moves without "
                    "your review + apply. Watch `assist events`."), "local-intent", None)
        if intent.kind == "point":
            outcome = await self._execute_point(
                intent.raw or intent.argument,
                explicit_target=intent.argument or None,
                consent_via=f"intent:{intent.source}",
                purpose="nus_pointer.grounding",
            )
            return (outcome.reply, "local-intent", outcome.as_receipt())
        if intent.kind == "capability":
            from .intents import spoken_capability_answer

            enabled = self.config.section("nus_pointer").get("enabled") is True
            return (await asyncio.to_thread(
                spoken_capability_answer, probes={"point": enabled},
                desk=self.desk.enabled),
                "local-intent", None)
        if intent.kind == "confirm":
            return (await asyncio.to_thread(self._confirm_last), "local-intent", None)
        return (None, "local-intent", None)

    _last_fact: int | None = None

    def _confirm_last(self) -> str:
        """"Confirm?" — look, then answer. Only a stored fact can be looked up."""
        from .intents import confirm_now

        said = [m for m in self.sessions.history(limit=8).get("messages") or []
                if m.get("role") == "assistant"]
        last = said[-1] if said else {}
        kept = (last.get("via") == "local-intent"
                and str(last.get("text") or "").startswith("Got it, I'll remember:"))
        if not kept or self._last_fact is None:
            return ("I can't confirm that: the last thing I said wasn't an action "
                    "I can check.")
        fact_id = int(self._last_fact)
        stored = any(int(f["id"]) == fact_id for f in self.store.list_facts())
        checked = confirm_now((f"fact #{fact_id}", stored))
        return ("Checked: that's saved." if checked["all_confirmed"]
                else "No, that isn't in my memory any more.")

    async def _connectivity_tick(self) -> None:
        # refresh() itself returns immediately without probing when the owner
        # forced offline; the socket probe runs off-loop in auto.
        status = await asyncio.to_thread(self.mode_manager.refresh, force=True)
        await self._note_connectivity_transition(status)

    async def _connectivity_loop(self) -> None:
        """Background posture checks; one failure is logged, never fatal.

        A bare `while True` around an unguarded probe meant any single exception
        ended the loop silently: the daemon kept running with a frozen
        connectivity state, never transitioning to/from offline again (BH-J2).
        """
        interval = float(self.config.section("connectivity").get(
            "health_check_interval_s", 20))
        while True:
            await asyncio.sleep(max(1.0, interval))
            try:
                await self._connectivity_tick()
            except Exception as exc:
                print(f"[assistd] connectivity check failed: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    async def _warm_speech_cache(self) -> None:
        """One warm cycle for the active voice, off the hot path (§18).

        Single-flight and repeatable: boot calls it before the socket serves, and
        a cold-cache ack (VB-2) schedules it again so the next press is audible.
        The ack gate opens when the cycle ends, however it ends - a cloud that
        cannot render must not park every future ack behind a timeout.
        """
        if self._warm_running:
            return
        self._warm_running = True
        self._warm_pending = True
        try:
            if not self.config.section("tts").get("enabled", True):
                return
            try:
                await asyncio.to_thread(self.speech.warm_due)
            except Exception as exc:
                # Text/UI ack still works; status/doctor carry the reason.
                self._ack_cache_ready.clear()   # a failed warm is not a ready cache
                await self.broadcast({"event": "speech.error", "error": str(exc),
                                      **self.speech.route("On it.")})
                return
            if self.speech.ack_cache_state()["complete"]:
                self._ack_cache_ready.set()
        finally:
            self._warm_running = False
            self._warm_pending = False

    async def _await_ack_cache(self, timeout: float = 2.0) -> None:
        """Queue the first acks after boot behind the warm (VB-13).

        Bounded on purpose: the hot path keeps its 300 ms promise even when the
        warm is still rendering, and a silent ack with a reason in `status` beats
        a hung handler.
        """
        if self._ack_cache_ready.is_set() or not (self._warm_pending or self._warm_running):
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._ack_cache_ready.wait()), timeout)
        except TimeoutError:      # asyncio.TimeoutError is this alias since 3.11
            pass

    def _schedule_rewarm_if_requested(self) -> None:
        """VB-2: a `cache_miss` on the speaking route is the trigger, not a verdict."""
        if self.speech.take_rewarm_request():
            self._ack_cache_ready.clear()
            self._track_task(asyncio.create_task(self._warm_speech_cache()))

    # -- lifecycle ---------------------------------------------------------------
    async def run(self) -> None:
        outstanding = self.store.outstanding_intents()
        if outstanding:
            # §4.2 recovery: surface, never silently drop. Repair/quarantine
            # tooling ships with the executor (Phase 4); Phase 0 reports.
            print(f"[assistd] WARNING: {len(outstanding)} uncommitted journal "
                  f"intent(s) from a previous run — inspect before enabling "
                  f"the executor.", flush=True)
        # VB-13: the ack cache starts warming BEFORE anything can ask for an ack,
        # and `_ack` queues behind it, so the first hotkey press after boot finds
        # audio instead of silence. Everything else on the socket is unaffected.
        # VB-10: if a previous run was SIGKILLed mid-playback (or mid-recording),
        # its audio children are still holding the sink and the microphone, and a
        # fresh daemon must not inherit that. pdeathsig covers the normal case;
        # this covers the kernel/thread arrangements where it does not fire.
        try:
            from .proc import audio_child_names, reap_orphans

            reaped = await asyncio.to_thread(
                lambda: reap_orphans(names=audio_child_names(self.config)))
            if reaped["killed"]:
                print(f"[assistd] released {len(reaped['killed'])} orphaned audio "
                      f"process(es) from a previous run: "
                      f"{', '.join(reaped['detail'])}", flush=True)
        except Exception as exc:            # never a reason to refuse to start
            print(f"[assistd] audio-orphan sweep failed: {exc}", flush=True)
        self._track_session()
        self._warm_pending = True
        warm_task = asyncio.create_task(self._warm_speech_cache())
        server = await serve(self.config.socket_path, self.handle,
                             on_disconnect=self._subscribers.discard)
        connectivity_task = asyncio.create_task(self._connectivity_loop())
        knock_task = asyncio.create_task(self._knock_due_loop())
        reminder_task = asyncio.create_task(self._reminder_loop())
        if self.config.section("whatsapp_line").get("enabled") is True:
            self._track_task(asyncio.create_task(self._phone_line_loop()))
            self._track_task(asyncio.create_task(self._vault_loop()))
        if self.config.section("instagram_line").get("enabled") is True:
            self._track_task(asyncio.create_task(self._insta_line_loop()))
        if self._hotword_wanted or self.config.section("hotword").get("autostart") is True:     # off for now can be on later
            self._track_task(asyncio.create_task(self._hotword_autostart()))
        if isinstance(self.helper.browser, chrome_link.SignedInBrowser):
            try:
                await self.helper.browser.listen()
            except OSError as exc:
                log_event("helper.chrome", level="error", verdict="not listening", detail=type(exc).__name__)
        if self.mailbox is not None:
            try:
                await self.mailbox.listen()
                if self.mailbox.wanted:
                    self._track_task(asyncio.create_task(self._mail_loop()))
            except OSError as exc:
                log_event("mail.link", level="error", verdict="not listening", detail=type(exc).__name__)
        if self.helper.ready():
            for job in self.helper.left_over():
                self._track_task(asyncio.create_task(self._finish_build(job) if job.sealed and self.builder else self._finish_job(job)))
                log_event("helper.resumed", detail=f"job={job.number}")
        if self.desk.enabled:
            self._track_task(asyncio.create_task(
                asyncio.to_thread(self.desk.index.ensure)))
            if self.speech.prefers_cloud_voice() and self.config.gemini_mode == "live":
                self._track_task(asyncio.create_task(self._say_often()))
        # WP0 watchdog (§4.2): auto-close a PTT/live session past the ceiling
        # with a visible marker (a missed release once held the mic ~9 min).
        watchdog_task = asyncio.create_task(self._session_watchdog_loop())
        _sd_notify("READY=1")
        print(f"[assistd] Tiema up · mode={self.config.gemini_mode} "
              f"· socket={self.config.socket_path}", flush=True)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # non-Unix fallback
                pass
        try:
            async with server:
                await stop.wait()
        finally:
            await self.aclose(extra_tasks=(connectivity_task, warm_task, knock_task,
                                           reminder_task,
                                           watchdog_task))

    async def aclose(self, *, extra_tasks=()) -> None:
        for task in (self._orb_task, self._session_task):
            if task is not None:
                task.cancel()
        if self._stop_event is not None:
            self._stop_event.set()
        try:
            await self._shutdown_relay_sessions()
        except Exception:  # noqa: S110 - relay loop stop must never block shutdown
            pass
        # Event capture first: bounded best-effort finalize (assembles the
        # document, releases the sleep-inhibit lock). A kill that skips this
        # is covered by `event stop` recovery from disk (§5).
        try:
            await self.event_service.close()
        except Exception:  # noqa: S110 - event finalize must never block daemon shutdown
            pass
        try:
            await self.errands.aclose()
        except Exception:  # noqa: S110 - errand cleanup must never block shutdown
            pass
        meeting, self._meeting = self._meeting, None
        meeting_task = meeting.get("task") if meeting is not None else None
        capture_error = None
        if meeting is not None:
            if meeting_task is not None:
                meeting_task.cancel()
            try:
                await meeting["dual"].aclose()
            except Exception as exc:
                capture_error = exc
        # Round Z: an open wake session is a live microphone — it is dropped
        # before the store closes so its closer can still write its marker.
        if self._wake_listen_task is not None and not self._wake_listen_task.done():
            self._wake_listen_abort("daemon closing")
        listen_task, self._wake_listen_task = self._wake_listen_task, None
        pointer_watcher = getattr(self._nus_pointer, "watcher", None)
        if self._nus_pointer is not None:
            self._nus_pointer.watcher = None
        tasks = [
            t for t in (*extra_tasks, self._dictation_task, meeting_task,
                        listen_task, pointer_watcher,
                        *self._meeting_stop_tasks, *self._background_tasks,
                        *self._probe_tasks)
            if t is not None
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if meeting is not None:
            self.mode = self._meeting_mode()
        self.phone.close()
        self.store.close()
        if capture_error is not None:
            print(f"[assistd] meeting capture cleanup failed: "
                  f"{type(capture_error).__name__}: {capture_error}",
                  file=sys.stderr, flush=True)


class CutOff(TimeoutError):
    """The internet went while she was waiting for an answer."""


#: How long threads get to finish once everything is closed. systemd allows five
#: seconds in all, and closing properly comes first.
LEAVE_S = 1.0


async def _run_and_leave(daemon, leave=os._exit) -> None:
    """Run until told to stop, then go, whatever a thread is still waiting for.

    By then the store is closed and the work put away. The question held open
    to WhatsApp kept the process up to 11 s more, so systemd killed five of
    eight restarts (2026-12-26).
    """
    await daemon.run()
    before = threading.active_count()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        await asyncio.get_running_loop().shutdown_default_executor(LEAVE_S)
    if any(t.name.startswith("asyncio_") and t.is_alive() for t in threading.enumerate()):
        print(f"[assistd] closed; not waiting for {before} threads", flush=True)
        sys.stdout.flush()
        sys.stderr.flush()
        leave(0)


def main() -> None:
    try:
        config = load_config()
    except ValueError as exc:
        # BH-K24: a malformed config must be one readable line in the
        # journal, not a traceback on every restart attempt.
        print(f"assistd: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(2) from None
    try:
        asyncio.run(_run_and_leave(Daemon(config)))
    except RuntimeError as exc:
        # Two-daemon refusal is a normal startup outcome, not a crash (BH-J4).
        print(f"assistd: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
