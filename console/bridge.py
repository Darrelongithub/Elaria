"""Local §5 WebSocket -> existing owner-authenticated daemon IPC; NOT an assistant.

No model SDK, configuration/key loading, microphone, storage or hands implementation.
The visualizer is untouched. Only validated, measured producer signals are forwarded.
Draft decisions are relayed to the daemon command gate, never executed here.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import socket
import stat
import struct
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

ENGINE_SHA = '5e32329105aac85368806d06f98ace0d2c04681f324b5d7349a9763f1efb6447'
MAX_FRAME = 65536
MAX_TEXT = 8192
PROBE_SECONDS = 3
TURN_SECONDS = 35  # probe + turn + delivery margin < the shell's 45-second abandonment
HEALTH_SECONDS = 3
MAX_CLIENTS = 4


class UndoRefused(Exception):
    pass


def undo_refusal(error):
    # Never expose daemon errors containing owner paths, tokens or snapshot data in chat/logs.
    error = str(error)[:8192]
    for marker, label in [('already answered', 'already-answered'), ('lapsed', 'lapsed'),
                          ('nothing was undone', 'drifted/refused'),
                          ('nothing undoable', 'nothing-undoable'), ('one operation', 'single-op-only'),
                          ('unknown undo ask', 'unknown-ask')]:
        if marker in error:
            return label
    return 'refused-or-seam-unavailable'


class IPCFailure(Exception):
    def __init__(self, *, uncertain=False):
        super().__init__('Daemon IPC unavailable or invalid; no automatic replay.')
        self.uncertain = uncertain


async def open_daemon(path):
    """Trust only the owner's mode-0600 Unix socket and kernel-authenticated peer."""
    info = path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise IPCFailure()
    reader, writer = await asyncio.open_unix_connection(path, limit=MAX_FRAME)
    try:
        peer = writer.get_extra_info('socket')
        raw = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        if struct.unpack('3i', raw)[1] != os.getuid():
            raise IPCFailure()
    except BaseException:
        writer.close()
        raise
    return reader, writer


async def close_daemon(writer):
    if writer is not None:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 1)


async def write_rpc(writer, method, params):
    writer.write((json.dumps({'id': 1, 'method': method, 'params': params}) + '\n').encode())
    await writer.drain()


def valid_draft_command(message):
    return (isinstance(message, dict) and set(message) == {'command', 'draft_id'}
            and message['command'] in ('draft.approve', 'draft.reject')
            and bounded_text(message['draft_id'], 128))


async def daemon_call(path: Path, method: str, params: dict, timeout: float) -> dict:
    """Bounded call. A lost response after send is uncertain, never retried."""
    if method not in {'status', 'console.say', 'undo.prepare', 'undo.apply',
                      'hands.request', 'console.command', 'console.board', 'console.act'}:
        raise ValueError('bridge IPC method not allowed')
    if method == 'console.command' and not valid_draft_command(params):
        raise ValueError('invalid gated command')
    writer = None
    sent = False
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await open_daemon(path)
            sent = True
            await write_rpc(writer, method, params)
            while line := await reader.readline():
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise TypeError('invalid frame')
                if 'ok' not in frame and 'event' in frame:
                    continue
                if frame.get('id') == 1 and frame.get('ok') is False:
                    if method.startswith('undo.'):
                        raise UndoRefused(undo_refusal(frame.get('error')))
                    if method == 'console.command':
                        raise CommandRefused()
                return rpc_result(frame)
            raise EOFError()
    except (OSError, ValueError, TypeError, RecursionError, EOFError, TimeoutError, IPCFailure) as exc:
        raise IPCFailure(uncertain=sent and (method in {'console.say', 'undo.apply', 'console.command', 'console.act'}
                         or method == 'hands.request' and params.get('action') != 'status')) from exc
    finally:
        await close_daemon(writer)


class CommandRefused(Exception):
    pass


def rpc_result(frame):
    if (not isinstance(frame, dict) or type(frame.get('id')) is not int or frame['id'] != 1
            or frame.get('ok') is not True or not isinstance(frame.get('result'), dict)):
        raise ValueError('invalid or rejected response')
    return frame['result']


STATES = ('idle', 'listening', 'thinking', 'speaking', 'error', 'offline',
          'pending-draft', 'phone-connected')
CAPTURE_STATES = ('armed', 'open', 'muted', 'stalled', 'released', 'unavailable', 'verifying')
DRAFT_STATES = ('approved', 'rejected', 'expired', 'sent')


def bounded_text(value, limit, *, empty=False):
    try:
        return (isinstance(value, str) and (empty or bool(value.strip()))
                and len(value.encode()) <= limit)
    except UnicodeError:
        return False


def validate_draft_event(frame):
    """Validate exact IF-2 shapes; the snippet is opaque untrusted text."""
    if set(frame) != {'event', 'draft'} or not isinstance(frame['draft'], dict):
        raise ValueError('invalid draft frame')
    draft = frame['draft']
    pending = frame['event'] == 'draft.pending'
    fields = ({'draft_id', 'conversation_id', 'recipient', 'snippet', 'state', 'created_at'}
              if pending else {'draft_id', 'state', 'outcome'})
    limits = ({'draft_id': 128, 'conversation_id': 128, 'recipient': 512, 'snippet': 8192,
               'created_at': 128} if pending else {'draft_id': 128, 'outcome': 8192})
    if (set(draft) != fields or draft['state'] not in (('pending',) if pending else DRAFT_STATES)
            or any(not bounded_text(draft[key], n, empty=key in ('snippet', 'outcome'))
                   for key, n in limits.items())):
        raise ValueError('invalid draft fields or state')
    return frame


def console_event(frame, draft_replay):
    """Allowlist of console-visible producer data; never forward arbitrary events or audio."""
    if not isinstance(frame, dict):
        raise TypeError('invalid event frame')
    event = frame.get('event')
    if event in ('draft.pending', 'draft.resolved'):
        return validate_draft_event(frame) if draft_replay else None
    if event == 'console.state':
        if set(frame) != {'event', 'state'} or frame['state'] not in STATES:
            raise ValueError('unknown console state')
        return {'t': 'state', 'name': frame['state']}
    if event == 'capture.state':
        if set(frame) not in ({'event', 'state'}, {'event', 'state', 'reason'}):
            raise ValueError('invalid capture state frame')
        if frame['state'] not in CAPTURE_STATES:
            raise ValueError('unknown capture state')
        reason = frame.get('reason')
        if reason is not None and not bounded_text(reason, 256):
            raise ValueError('invalid capture state reason')
        forward = {'t': 'capture-state', 'name': frame['state']}
        if reason:
            forward['reason'] = reason
        return forward
    if event == 'capture.levels':
        keys = ('raw_peak', 'processed_peak', 'limited_samples')
        if (set(frame) != {'event', *keys}
                or any(type(frame[k]) not in (int, float) or not 0 <= frame[k] <= 1
                       for k in keys[:2])
                or type(frame['limited_samples']) is not int
                or not 0 <= frame['limited_samples'] < 2**53):
            raise ValueError('invalid capture levels')
        return {'t': 'levels', 'role': 'input', 'level': frame['processed_peak'],
                'source': 'capture.levels', 'measured': True, **{k: frame[k] for k in keys}}
    return None


def readiness(status: dict) -> str | None:
    if status.get('running') is not True:
        return 'Daemon is not running.'
    if status.get('gemini_mode') != 'live':
        return 'Daemon is not in live mode. No mock/fixture turn was sent.'
    # ModeStatus.is_online uses the preference-resolved effective_mode enum.
    # `mode` is only its lowercase display alias; network health is NOT preference.
    connectivity = status.get('connectivity')
    if (not isinstance(connectivity, dict)
            or connectivity.get('effective_mode') != 'ONLINE'
            or connectivity.get('online') is not True
            or connectivity.get('offline') is not False
            or connectivity.get('forced_offline') is not False):
        return 'Daemon is offline or connectivity is unknown. No turn was sent.'
    return None


def reply_message(result: dict, request_id: int) -> dict:
    """Never relabel fixture, queued, withheld or fallback text as model output."""
    # F29: daemon gateway is the sole playback owner. Explicitly omit result.audio;
    # no URL/bytes/element reaches the renderer and no second playback path is mounted.
    reply = {'t': 'reply', 'id': request_id}
    via = result.get('via')
    if not isinstance(via, str):
        return {**reply, 'error': '[UNCONFIRMED] Missing reply provenance.'}
    try:
        if isinstance(result.get('reply'), str):
            result['reply'].encode('utf-8')
    except UnicodeError:
        return {**reply, 'error': '[INVALID] Daemon reply is not valid UTF-8.'}
    if result.get('withheld') is not None or via == 'withheld':
        reply['error'] = '[WITHHELD] The daemon withheld this reply; not a model answer.'
    elif result.get('mode') != 'live' or result.get('fixture') is not None:
        reply['error'] = '[NOT LIVE] Mock, fixture or unconfirmed mode; reply not presented.'
    elif via == 'local-queue' or result.get('queued_job_id') is not None:
        reply['error'] = '[QUEUED] Daemon queued the turn; no model answer. Do not replay it.'
    elif via == 'local':
        reply['error'] = '[OFFLINE] Show-off turn stayed local; no model answer.'
    elif via == 'local-timeout-fallback':
        reply['error'] = '[TIMEOUT] No model answer; daemon fallback not presented.'
    elif not isinstance(result.get('reply'), str) or not result['reply'].strip():
        reply['error'] = '[EMPTY] No text reply from the daemon.'
    elif len(result['reply'].encode('utf-8')) > MAX_FRAME // 2:
        reply['error'] = '[BOUND] Reply exceeds the bridge display limit; not truncated.'
    elif (via == 'showoff' or re.fullmatch(r'gemini(-[a-z-]+)?', via)) and result.get('model'):
        reply.update(text=result['reply'], provenance='live-model')
    elif via in {'errand', 'guest-deflection', 'showoff-refusal'} or re.fullmatch(r'local-[a-z-]+', via):
        # Done in plain code. Where it came from travels beside the reply, not in it.
        reply.update(text=result['reply'], provenance='local-daemon')
    else:
        reply['error'] = '[UNCONFIRMED] Unrecognised reply provenance; not a model answer.'
    return reply


# Advisory input-shape observer, not a dispatcher or authority. Pinned grammar source:
# a6cc1507fb798bcbe1d9998bfcc8f2cb69cff8e1:src/assistant/intents.py:25-59.
# The daemon's returned via is authoritative for reply provenance; its executed kind is absent.
OBSERVED_PATTERNS = [
    ("halt", re.compile(r"^\s*(?:halt|stop everything|panic stop)(?:\s+(?:now|please))*\s*[!.]*\s*$", re.IGNORECASE)),
    ("status", re.compile(r"^\s*(status|are you (up|running|alive)|health)\s*\??\s*$", re.IGNORECASE)),
    ("mode_offline", re.compile(r"^\s*(go offline|offline mode|force offline|disconnect)\s*[!.]*\s*$", re.IGNORECASE)),
    ("mode_online", re.compile(r"^\s*(go online|online mode|reconnect)\s*[!.]*\s*$", re.IGNORECASE)),
    ("mode_auto", re.compile(r"^\s*(auto mode|connectivity auto|automatic mode)\s*[!.]*\s*$", re.IGNORECASE)),
    ("queue_status", re.compile(r"^\s*(queue status|what'?s queued|what is queued|show (the )?queue)\s*\??\s*$", re.IGNORECASE)),
    ("queue_drain", re.compile(r"^\s*(drain (the )?queue|process (the )?queue)\s*[!.]*\s*$", re.IGNORECASE)),
    ("cost", re.compile(r"^\s*(?:cost|spend|quota|usage|(?:api|gemini|token|my)\s+(?:cost|spend|quota|usage)|how much (?:have|did) (?:i|we) (?:spend|use)(?:\s+today|\s+this\s+month)?)\s*[?.!]*\s*$", re.IGNORECASE)),
    ("undo", re.compile(r"^\s*undo(?:\s+since\s+(\S+))?\s*[!.]*\s*$", re.IGNORECASE)),
    ("remember", re.compile(r"^\s*remember\s+(?:that\s+)?(.+?)\s*$", re.IGNORECASE | re.DOTALL)),
    ("forget", re.compile(r"^\s*forget\s+(?:about\s+)?(.+?)\s*$", re.IGNORECASE)),
    ("where", re.compile(r"^\s*(?:where(?:'s| is| are)|find(?: me)?|locate)\s+(.+?)\s*\??\s*$", re.IGNORECASE)),
    ("search", re.compile(r"^\s*search\s+(?:for\s+)?(.+?)\s*$", re.IGNORECASE)),
    ("organise", re.compile(r"^\s*(?:organi[sz]e|sort(?:\s+out)?|tidy)\s+(.+?)\s*$", re.IGNORECASE)),
    # Phase 7: the ladder speaks Kiswahili too — same narrow grammar.
    # (simama = stop, hali = status, gharama = cost, kumbuka = remember,
    # sahau = forget, iko wapi = where is, tafuta = search, panga = organise,
    # rudisha = restore/undo.)
    ("halt", re.compile(r"^\s*(simama|wacha yote|simamisha yote)\s*[!.]*\s*$", re.IGNORECASE)),
    ("status", re.compile(r"^\s*(hali|uko sawa|unaendelea vipi)\s*\??\s*$", re.IGNORECASE)),
    ("mode_offline", re.compile(r"^\s*(enda nje ya mtandao|hali ya nje ya mtandao)\s*[!.]*\s*$", re.IGNORECASE)),
    ("mode_online", re.compile(r"^\s*(rudi mtandaoni|enda mtandaoni|hali ya mtandaoni)\s*[!.]*\s*$", re.IGNORECASE)),
    ("mode_auto", re.compile(r"^\s*(hali ya kiotomatiki|kiotomatiki)\s*[!.]*\s*$", re.IGNORECASE)),
    ("queue_status", re.compile(r"^\s*(hali ya foleni|foleni ikoje|onyesha foleni)\s*\??\s*$", re.IGNORECASE)),
    ("queue_drain", re.compile(r"^\s*(tenda foleni|chakata foleni)\s*[!.]*\s*$", re.IGNORECASE)),
    ("cost", re.compile(r"^\s*(?:gharama|nimetumia kiasi gani|quota)\s*[?.!]*\s*$", re.IGNORECASE)),
    ("undo", re.compile(r"^\s*(rudisha|tenda upya)(?:\s+tangu\s+(\S+))?\s*[!.]*\s*$", re.IGNORECASE)),
    ("remember", re.compile(r"^\s*kumbuka\s+(?:kwamba\s+)?(.+?)\s*$", re.IGNORECASE | re.DOTALL)),
    ("forget", re.compile(r"^\s*sahau\s+(?:kuhusu\s+)?(.+?)\s*$", re.IGNORECASE)),
    ("where", re.compile(r"^\s*(?:iko wapi|wapi)\s+(.+?)\s*\??\s*$", re.IGNORECASE)),
    ("search", re.compile(r"^\s*tafuta\s+(.+?)\s*$", re.IGNORECASE)),
    ("organise", re.compile(r"^\s*(?:panga|ratibu)\s+(.+?)\s*$", re.IGNORECASE)),
]


def observed_intent(text):
    text = re.sub(r"^(?:(?:hey|hi|hello)\s+)?(?:tiema|elaria)\b[\s,!:.-]*", '', text.strip(),
                  flags=re.IGNORECASE)
    return next((kind for kind, pattern in OBSERVED_PATTERNS if pattern.match(text)), None)



# Consumer registry, not an execution dispatcher. Source/limits in the Task B report.
# A route existing is NOT readiness, approval, completion, or a fresh-file capability.
CAPABILITIES = {
    'status': 'Daemon status snapshot; not proof that other operations work now.',
    'cost': 'Recorded usage/quota snapshot; not a live billing guarantee.',
    'where': 'Indexed references, with possible model fallback; no fresh-file read.',
    'search': 'Indexed matches, with possible model fallback; no fresh-file analysis.',
    'remember': 'Existing typed fact storage; structured receipt displayed when supplied by daemon.',
    'forget': 'Existing typed matching-fact deactivation, not erasure; structured affected-ID receipt when supplied.',
    'halt': 'Existing daemon halt route; acknowledgement is not proof of every effect stopping.',
    'undo': 'Single-op private prepare/review/apply card; bare undo unchanged. No approval in chat.',
    'organise': 'Existing configured-root index/plan building; metadata writes, no apply here.',
}
BRIDGE_FACTS = (
    'Bridge facts: text-only; no speech. What she can do is decided by the daemon, not here. '
    'Status, console.say and the explicit undo prepare/apply review seam are the only RPCs used. '
    'Registry entries describe routes, not current readiness or permission. '
    'No prior model claim is confirmed. This answer does not probe or execute the daemon.'
)

def capability_boundary(text):
    """Return only static registry/bridge facts, or None for the existing conversational path.

    Existing typed intent shapes win BEFORE inspection, so unsupported-action words in
    remember/search/etc payloads cannot become a refusal or a different operation.
    """
    if observed_intent(text):
        return None
    # Requests used to be refused here before the daemon saw them ("open", "send",
    # "can you..."). It now does many of them, and refuses the rest itself.
    normalized = ' '.join(text.casefold().split()).rstrip('?.!')
    namespace = re.match(r'^(capability|capabilities)(?:\s+(.*))?$', normalized)
    if not namespace:
        return None
    name = namespace[2]
    if name in CAPABILITIES:
        heading = 'Registered route (not execution or readiness):'
        entries = [name]
    else:
        heading = 'Registered routes; anything else is passed to the daemon, which says what it cannot do:'
        entries = list(CAPABILITIES)
    return ('[BRIDGE REGISTRY — deterministic, no model call]\n' + heading + '\n' +
            '\n'.join(f'- {name}: {CAPABILITIES[name]}' for name in entries) + '\n' + BRIDGE_FACTS)


def positive_id(value):
    return type(value) is int and 0 < value <= 2**53 - 1


def fact_receipt_rows(value):
    """Consume 4218ef0/7b374d1 producer receipts, not prose or sampled history.

    Only bounded metadata is displayed; stored fact text and unknown fields are never copied.
    These are daemon-reported readbacks, not independent verification or durable receipts.
    """
    if not isinstance(value, dict):
        return None

    def label(item):
        return isinstance(item, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', item)

    if value.get('receipt') == 'remember':
        confidence = value.get('confidence')
        if not (positive_id(value.get('fact_id')) and label(value.get('kind'))
                and label(value.get('source')) and value.get('active') is True
                and (confidence is None or (type(confidence) in (float, int)
                     and 0 <= confidence <= 1))
                and value.get('retention') == 'until_forgotten'
                and value.get('restore') == 'row_preserved_no_api'):
            return None
        return [(f"Remember receipt (daemon active-row readback): fact #{value['fact_id']}; "
                f"kind={value['kind']}; source={value['source']}; active=true; confidence={confidence}."),
                'Retention: until_forgotten. Restore: row_preserved_no_api; no restore API or erasure guarantee.']
    if value.get('receipt') == 'forget':
        ids, facts = value.get('fact_ids'), value.get('facts')
        count = value.get('forgotten')
        if not (type(count) is int and 0 <= count <= 1000
                and isinstance(ids, list) and len(ids) == count
                and all(positive_id(fid) for fid in ids) and len(set(ids)) == count
                and isinstance(facts, list) and len(facts) == count
                and isinstance(value.get('corr_id'), str)
                and re.fullmatch(r'[a-f0-9]{32}', value['corr_id'])
                and isinstance(value.get('corr_ts'), str)
                and re.fullmatch(r'[0-9T:.+Z-]{10,40}', value['corr_ts'])):
            return None
        indexed = {}
        for fact in facts:
            if not (isinstance(fact, dict) and positive_id(fact.get('id'))
                    and fact['id'] in ids and fact['id'] not in indexed
                    and isinstance(fact.get('state'), str)
                    and fact['state'] in {'inactive', 'still-active', 'unknown'}
                    and (fact.get('kind') is None or label(fact['kind']))):
                return None
            indexed[fact['id']] = fact
        rows = [f'Forget receipt (daemon-reported): {count} fact(s) affected.' if count
                else 'Forget receipt: no match; no fact was deactivated.',
                f"Decision correlation: {value['corr_id']} at {value['corr_ts']}."]
        for fid in ids[:8]:
            fact = indexed[fid]
            rows.append(f"Fact #{fid}: kind={fact.get('kind')}; readback={fact['state']}.")
        if count > 8:
            rows.append(f'{count - 8} further affected IDs omitted from this bounded display; not a complete list.')
        rows.append('Producer declares versions and durable receipt absent; corr_id + corr_ts is the decision identity.')
        return rows
    return None


def attribution(result, reply, text, observation):
    """Bounded metadata separate from model prose. No extra RPCs or hidden content leakage.

    The history tail is sampled AFTER _ask and can race another caller. Even a matching tail
    is only a candidate conversation reference, never a request-bound operation receipt.
    """
    rows = [f'Bridge observation: {observation} (not a durable journal receipt).']
    kind = observed_intent(text)
    rows.append('Input shape (advisory): ' + (kind or 'unclassified; executed intent not on wire') + '.')
    rows.append('Operation journal reference: not supplied by console.say; mainline seam required.')
    if 'text' not in reply:
        rows.append('Reply not displayed; execution/effect not established. No automatic replay.')
        return rows
    via = result.get('via')
    rows.append('Reply provenance: ' + str(reply.get('provenance')) + ' / ' + str(via) + '.')
    if reply.get('provenance') == 'live-model':
        rows.append('Model prose is not a capability confirmation, approval or effect receipt.')
    conversation = result.get('conversation')
    cid = result.get('conversation_id')
    if positive_id(cid):
        rows.append(f'Daemon conversation reference: #{cid} (not an operation reference).')
    else:
        rows.append('Daemon conversation reference: unavailable.')
    if 'message_id' in result or 'user_message_id' in result:
        for field, name in [('message_id', 'assistant'), ('user_message_id', 'user')]:
            mid = result.get(field)
            rows.append(f'Causal {name} message: #{mid} (producer turn append, not an operation ID).'
                        if positive_id(mid) else f'Causal {name} message: absent or invalid; not inferred.')
    else:
        # Legacy producer compatibility only. Never replace causal IDs with a sampled tail.
        messages = conversation.get('messages') if isinstance(conversation, dict) else None
        tail = messages[0] if isinstance(messages, list) and len(messages) == 1 else None
        if (positive_id(cid) and isinstance(conversation, dict) and conversation.get('id') == cid
                and isinstance(tail, dict) and positive_id(tail.get('id'))
                and tail.get('role') == 'assistant' and tail.get('channel') == 'console'
                and tail.get('via') == via and tail.get('text') == result.get('reply')):
            rows.append(f'Returned conversation-tail message: #{tail["id"]}; matching text, '
                        'NOT request-bound (concurrent turns may race).')
        else:
            rows.append('Message reference: unavailable or tail not correlated; no attribution inferred.')
    local = reply.get('provenance') == 'local-daemon'
    body = result.get('reply', '')
    if kind in {'where', 'search'}:
        if not local or via != 'local-memory':
            rows.append('Lookup outcome: model fallback / non-index response; no verified index hit.')
        else:
            rows.append('Lookup outcome: daemon local-memory reply, not a fresh-file read.')
            lines = body.splitlines()
            valid = False
            if kind == 'where' and lines:
                match = re.fullmatch(r'Found ([1-3]) candidate\(s\) locally:', lines[0])
                valid = bool(match and len(lines[1:]) == int(match[1])
                             and all(x.startswith('- ') for x in lines[1:]))
            elif kind == 'search' and lines and lines[0] == 'Local matches:':
                valid = 0 < len(lines[1:]) <= 6 and all(
                    re.match(r'^- \[(document|fact|transcript)\] ', x) for x in lines[1:])
            if valid and all(len(x) <= 700 for x in lines[1:]):
                rows.extend('Daemon-reported hit text (unstructured): ' + x[2:] for x in lines[1:])
            else:
                rows.append('Structured indexed refs: unavailable; inspect the local reply, not an inferred receipt.')
    receipt = result.get('receipt')
    fact_rows = fact_receipt_rows(receipt) if local and via == 'local-intent' else None
    if fact_rows:
        rows.extend(fact_rows)
        rows.append('Deactivation-not-erasure: fact text and conversation history may remain.')
    elif kind == 'remember':
        rows.extend(['Fact ID and kind: not supplied or invalid in this reply; not inferred from prose.',
                     'Retention limit: deactivation is not erasure; no valid structured receipt supplied.'])
    elif kind == 'forget':
        count = re.fullmatch(r'Forgotten \(([0-9]{1,19}) fact\(s\) deactivated\).', body)
        rows.append('Affected count (daemon-reported, not independently verified): ' +
                    (count[1] if local and via == 'local-intent' and count else 'unavailable') + '.')
        rows.append('Affected-ID receipt absent or invalid in this reply; not inferred from prose.')
        rows.append('Deactivation-not-erasure: fact text and conversation history may remain.')
    if kind == 'organise':
        rows.append('Resolved root set: not supplied on this wire; do not infer it from the request.')
        rows.append('Audited semantics (not an execution receipt): configured-root reads; '
                    'index/chunk/status, plan/item and shadow-log writes; no apply in this intent.')
        plan = re.fullmatch(r'Shadow plan\(s\) ((?:#[0-9]+(?:, )?)+) building — nothing moves '
                            r'without your review \+ apply. Watch `assist events`\.', body)
        if local and via == 'local-intent' and plan and len(plan[1]) <= 500:
            rows.append('Plan references from daemon reply: ' + plan[1] + '; started is not completed.')
    if kind == 'undo':
        rows.append('Undo gate belongs to mainline; this bridge does not establish approval or reversal.')
    return rows


VIEWS = ('chat', 'messages', 'activity', 'plans', 'work', 'knows', 'settings')
ACTS = ('tell', 'settle', 'name', 'drop_reminder', 'tick', 'add', 'forget', 'stop_job', 'open_job', 'set', 'hear')
BOARD_SECONDS = 2


def valid_look(message):
    return (set(message) == {'t', 'view', 'person'} and message['view'] in VIEWS
            and isinstance(message['person'], str) and re.fullmatch('[0-9a-f]{0,16}', message['person']) is not None)


def valid_act(message):
    return (set(message) == {'t', 'id', 'do', 'on', 'text'} and message['do'] in ACTS
            and type(message['id']) is int and 0 < message['id'] <= 2**53 - 1
            and bounded_text(message['on'], 160) and bounded_text(message['text'], 4000, empty=True))


def validate_send(message: dict) -> str | None:
    if set(message) - {'t', 'id', 'text', 'session', 'history'}:
        return 'Unsupported send fields; no turn sent.'
    text = message.get('text')
    if not isinstance(text, str) or not text.strip() or len(text.encode('utf-8')) > MAX_TEXT:
        return 'Text must be nonempty and at most 8192 UTF-8 bytes; no turn sent.'
    history = message.get('history', [])
    if not isinstance(history, list) or len(history) > 20:
        return 'History must be an array of at most 20 entries; no turn sent.'
    if not isinstance(message.get('session', ''), str):
        return 'Session label must be text; no turn sent.'
    return None



# e7316b985e4463d961a2ec51af6a4023360a261c:src/assistant/daemon.py:2844
UNDO_FIELDS = {'op_id', 'plan_id', 'ts', 'op', 'src', 'dst',
               'sha256_before', 'sha256_after', 'status'}


def undo_scope(text):
    text = re.sub(r"^(?:(?:hey|hi|hello)\s+)?(?:tiema|elaria)\b[\s,!:.-]*", '', text.strip(), flags=re.IGNORECASE)
    # Existing scoped typed forms. Bare forms deliberately do NOT enter the new route.
    match = re.fullmatch(r'(?:undo\s+since|(?:rudisha|tenda upya)\s+tangu)\s+(\S+?)\s*[!.]*', text, re.IGNORECASE)
    if match:
        return {'since': match[1]}
    match = re.fullmatch(r'undo review #([1-9][0-9]{0,14})', text, re.IGNORECASE)
    return {'op_id': int(match[1])} if match else None


def validate_undo(result):
    if not isinstance(result, dict) or set(result) != {
            'token', 'ask_sha256', 'snapshot', 'prepared_at', 'age_s', 'expires_in_s'}:
        raise UndoRefused('invalid-prepare-envelope')
    if len(json.dumps(result).encode()) > MAX_FRAME // 2:
        raise UndoRefused('oversized-prepare')
    snap = result['snapshot']
    if (not isinstance(snap, dict) or set(snap) != UNDO_FIELDS
            or not positive_id(snap['op_id'])
            or snap['plan_id'] is not None and not positive_id(snap['plan_id'])
            or snap['op'] not in {'move', 'rename', 'copy', 'mkdir', 'trash'}
            or snap['status'] not in {'intent', 'copied', 'committed'}):
        raise UndoRefused('invalid-single-operation-snapshot')
    for key in ['ts', 'src', 'dst']:
        if not isinstance(snap[key], str) or not 0 < len(snap[key]) <= 4096:
            raise UndoRefused('invalid-snapshot-field')
    for key in ['sha256_before', 'sha256_after']:
        if snap[key] is not None and (not isinstance(snap[key], str) or not re.fullmatch('[0-9a-f]{64}', snap[key])):
            raise UndoRefused('invalid-snapshot-hash')
    digest = hashlib.sha256(json.dumps(snap, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if result['ask_sha256'] != digest:
        raise UndoRefused('snapshot-digest-mismatch')
    if not isinstance(result['token'], str) or not re.fullmatch('[0-9a-f]{32}', result['token']):
        raise UndoRefused('invalid-seam-token')
    if not isinstance(result['prepared_at'], str) or len(result['prepared_at']) > 80:
        raise UndoRefused('invalid-preparation-time')
    if any(type(result[k]) not in (int, float) or not math.isfinite(result[k]) for k in ['age_s', 'expires_in_s']):
        raise UndoRefused('invalid-expiry')
    if not 0 <= result['age_s'] < result['expires_in_s'] <= 600:
        raise UndoRefused('invalid-expiry')
    return snap


def validate_hands(value):
    """Bounded sidebar metadata. No daemon tokens, arbitrary fields or raw output retained."""
    if not isinstance(value, dict) or len(json.dumps(value).encode()) > 32000:
        raise ValueError('invalid hands envelope')
    if (not isinstance(value.get('instance'), str) or not re.fullmatch('[a-f0-9]{32}', value['instance'])
            or value.get('inventory_sha256') != '7e0f01ff2396c292f05528261d349142f1c6e08eed948847ee1300633a1aafcd'
            or type(value.get('open')) is not bool or type(value.get('prompt_always')) is not bool
            or value.get('askFallback') != 'deny' or not isinstance(value.get('events'), list)
            or len(value['events']) > 32):
        raise ValueError('invalid hands metadata')
    result = {k: value[k] for k in ('instance', 'inventory_sha256', 'open', 'prompt_always', 'askFallback')}
    result['total_events'] = value.get('total_events', len(value['events']))
    if type(result['total_events']) is not int or not len(value['events']) <= result['total_events'] <= 2000:
        raise ValueError('invalid hands journal count')
    result['events'] = []
    for row in value['events']:
        if (not isinstance(row, dict) or row.get('phase') not in {'PLAN', 'ASK', 'CONSENT', 'DENIAL', 'ACTION', 'OBSERVATION', 'READ'}
                or not positive_id(row.get('seq')) or not isinstance(row.get('reason'), str)
                or not re.fullmatch('[a-z0-9-]{1,100}', row['reason'])):
            raise ValueError('invalid hands event')
        result['events'].append({k: row[k] for k in ('seq', 'instance', 'phase', 'reason', 'action',
            'plan_hash', 'verification', 'exit_code', 'stdout_sha256', 'target_sha256') if k in row})
    ask = value.get('ask')
    result['ask'] = None
    if ask is not None:
        if (not isinstance(ask, dict) or set(ask) != {'token', 'digest', 'plan', 'remaining_s', 'allow_always', 'default', 'askFallback'}
                or not isinstance(ask['token'], str) or not re.fullmatch('[a-f0-9]{32}', ask['token'])
                or type(ask['remaining_s']) not in {int, float} or not 0 < ask['remaining_s'] <= 120
                or ask['default'] != 'allow-once' or ask['askFallback'] != 'deny'
                or type(ask['allow_always']) is not bool or not isinstance(ask['plan'], dict)):
            raise ValueError('invalid hands ask')
        plan = ask['plan']
        if (set(plan) != {'contract', 'inventory_sha256', 'plan', 'cwd_identity', 'evidence'}
                or plan['contract'] != 'headless-exact-argv-v1'
                or plan['inventory_sha256'] != value['inventory_sha256']
                or not isinstance(plan['plan'], dict) or set(plan['plan']) != {'steps'}
                or not isinstance(plan['plan']['steps'], list) or not 1 <= len(plan['plan']['steps']) <= 4
                or not isinstance(plan['evidence'], list) or len(plan['evidence']) != len(plan['plan']['steps'])):
            raise ValueError('unknown hands plan contract')
        for step in plan['plan']['steps']:
            if (not isinstance(step, dict) or set(step) != {'i', 'tier', 'tool', 'argv', 'cwd', 'env_diff'}
                    or step['tier'] != 2 or step['tool'] != 'exec' or step['env_diff'] != {}
                    or not isinstance(step['argv'], list) or len(step['argv']) != 3
                    or any(not isinstance(a, str) or len(a) > 4096 for a in step['argv'])
                    or not isinstance(step['cwd'], str) or len(step['cwd']) > 4096):
                raise ValueError('invalid hands argv disclosure')
        sha = hashlib.sha256(json.dumps(ask['plan'], sort_keys=True, separators=(',', ':'),
                                       ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        if ask['digest'] != sha:
            raise ValueError('hands plan digest mismatch')
        result['ask'] = {k: ask[k] for k in ('digest', 'plan', 'remaining_s', 'allow_always', 'default', 'askFallback')}
    return result


class Bridge:
    def __init__(self, socket_path: Path, assets: Path, *, port=8744, rpc=daemon_call):
        self.socket_path, self.assets, self.port, self.rpc = socket_path, assets, port, rpc
        self.token = secrets.token_urlsafe(32)  # local pairing token, NEVER a model API key
        self.clients = set()
        self.turns = set()
        self.busy = False
        self.uncertain = False
        self.observation_prefix = secrets.token_hex(6)
        self.observation_n = 0
        self.undo_asks = {}  # connection-bound, memory only; daemon tokens never enter the browser
        self.review_private = False
        self.draft_ready = set()
        self.looking = {}  # connection -> the screen it shows; screens hold no authority
        self.board_due = {}  # connection -> set when its screen changed or a button was pressed
        self.hands_asks = {}  # connection-bound ephemeral tokens; never browser storage
        # Load only exact assets, never route a caller-controlled filesystem path.
        engine = (assets / 'elaria-visualizer.js').read_bytes()
        if hashlib.sha256(engine).hexdigest() != ENGINE_SHA:
            raise ValueError('gate_verbatim: engine SHA mismatch; refusing to serve')
        self.shell = (assets / 'index.html').read_bytes()
        if engine not in self.shell:
            raise ValueError('gate_verbatim: built shell does not contain the pinned engine')
        self.bootstrap = (assets / 'bridge-client.js').read_bytes()
        self.logger = logging.getLogger('elaria.console.bridge')
        self.logger.handlers = [logging.NullHandler()]
        self.logger.propagate = False  # never log handshake URLs/pairing tokens or turn bodies

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.port}'

    def response(self, code, body=b'', content_type='text/plain; charset=utf-8'):
        headers = Headers({
            'Content-Type': content_type, 'Content-Length': str(len(body)),
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'SAMEORIGIN',
            'Content-Security-Policy': (
                "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
                "frame-src 'self'; frame-ancestors 'self'; img-src 'self' data:; "
                f"connect-src ws://127.0.0.1:{self.port}; base-uri 'none'; form-action 'none'"),
        })
        return Response(code, HTTPStatus(code).phrase, headers, body)

    def page(self):
        return ('''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tiema — local text wire</title><style>
html,body{margin:0;height:100%;background:#110d1c;color:#dbd2ed;font:12px monospace}
body{overflow:hidden}
iframe{display:block;border:0;width:100%;height:100%}
iframe[hidden]{display:none}
#wire-error:not([hidden]){position:fixed;inset:0;margin:0;padding:24px;
background:#110d1c;color:#e3bd80;z-index:1}
</style><script src="/bridge-client.js" defer></script></head><body>
<p id="wire-error" role="alert" hidden></p>
<iframe id="console" title="Tiema console"></iframe></body></html>''').encode()

    def process_request(self, connection, request):
        try:
            host = request.headers.get('Host')
            origin = request.headers.get('Origin')
            site = request.headers.get('Sec-Fetch-Site')
            url = urlsplit(request.path)
            if host != f'127.0.0.1:{self.port}' or url.scheme or url.netloc or url.fragment:
                return self.response(403)
            # A private local launch file navigates to the public, token-free bootstrap.
            # Allow only that top-level navigation shape; never relax protected assets,
            # WebSocket Origin/site checks, iframe embedding, or cross-origin fetches.
            public_navigation = (url.path == '/' and not url.query and origin is None
                                 and request.headers.get('Sec-Fetch-Mode') == 'navigate'
                                 and request.headers.get('Sec-Fetch-Dest') == 'document')
            if (origin not in (None, self.origin)
                    or (site == 'cross-site' and not public_navigation)):
                return self.response(403)
            if url.path in {'/elaria', '/console'}:
                params = parse_qs(url.query, strict_parsing=True)
                if (set(params) != {'token'}
                        or len(params['token']) != 1
                        or not secrets.compare_digest(params['token'][0].encode(), self.token.encode())):
                    return self.response(403)
                if url.path == '/console':
                    return self.response(200, self.shell, 'text/html; charset=utf-8')
                if origin != self.origin:
                    return self.response(403)
                if len(self.clients) >= MAX_CLIENTS:
                    return self.response(503)
                return None
            if url.query or request.headers.get('Upgrade'):
                return self.response(404)
            if url.path == '/':
                return self.response(200, self.page(), 'text/html; charset=utf-8')
            if url.path == '/bridge-client.js':
                return self.response(200, self.bootstrap, 'text/javascript; charset=utf-8')
            return self.response(404)
        except (ValueError, KeyError):
            return self.response(403)

    async def emit(self, ws, **message):
        payload = json.dumps(message, ensure_ascii=False, allow_nan=False)
        # Last-resort guard: never reflect the launch credential, even if a producer echoes it.
        if self.token in payload:
            raise ValueError('protected credential in wire payload')
        await asyncio.wait_for(ws.send(payload), 2)

    async def events(self, ws):
        """One ordered daemon subscription per connection, replayed by producer on reconnect."""
        writer = None
        try:
            async with asyncio.timeout(PROBE_SECONDS):
                reader, writer = await open_daemon(self.socket_path)
                await write_rpc(writer, 'events.subscribe', {'console_replay': True})
                result = rpc_result(json.loads(await reader.readline()))
                if result.get('subscribed') is not True:
                    raise ValueError('event subscription unavailable')
            replay = result.get('console_replay') is True
            if replay:
                self.draft_ready.add(ws)
            while line := await reader.readline():
                frame = console_event(json.loads(line), replay)
                if frame is not None:
                    await self.emit(ws, **frame)
            raise EOFError()
        except ConnectionClosed:
            pass
        except (OSError, ValueError, TypeError, RecursionError, EOFError, TimeoutError, IPCFailure):
            self.draft_ready.discard(ws)
            # No payload, endpoint or producer error is reflected. Reconnect always re-subscribes.
            await ws.close(code=1013, reason='Console event stream unavailable or invalid')
        finally:
            self.draft_ready.discard(ws)
            await close_daemon(writer)

    async def draft_command(self, ws, message):
        status = 'refused'
        try:
            if not await self.probe() and ws in self.draft_ready:
                result = await self.rpc(self.socket_path, 'console.command', message, TURN_SECONDS)
                if result.get('accepted') is not True:
                    raise IPCFailure(uncertain=True)
                status = 'accepted'
        except CommandRefused:
            pass
        except IPCFailure as exc:
            if exc.uncertain:
                self.uncertain = True
                status = 'unknown'
        except (ValueError, TypeError):
            self.uncertain = True
            status = 'unknown'
        finally:
            self.busy = False
        with suppress(ConnectionClosed, TimeoutError):
            await self.emit(ws, t='draft-command-result', draft_id=message['draft_id'], status=status)

    async def probe(self):
        try:
            status = await self.rpc(self.socket_path, 'status', {}, PROBE_SECONDS)
            company = status.get('company')
            self.review_private = (isinstance(company, dict) and company.get('company') is False
                                   and company.get('restricted') is False)
            return readiness(status)
        except IPCFailure:
            self.review_private = False
            return 'Daemon unavailable. No turn sent.'

    async def health(self, ws):
        while True:
            await asyncio.sleep(HEALTH_SECONDS)
            problem = await self.probe()
            if ws in self.undo_asks:
                await self.emit(ws, t='undo-privacy', allowed=self.review_private and not problem)
            if problem:
                await self.emit(ws, t='state', name='offline', reason=problem)
                await ws.close(code=1013, reason='Daemon not live-ready; reconnect later')
                return

    async def boards(self, ws):
        """What the open screen shows, sent when it changes. Apart from the chat: she may be busy there."""
        due, sent = self.board_due[ws], None
        while True:
            due.clear()
            with suppress(IPCFailure):
                board = await self.rpc(self.socket_path, 'console.board', dict(self.looking[ws]), PROBE_SECONDS)
                if board != sent:
                    await self.emit(ws, t='board', board=board)
                    sent = board
            with suppress(TimeoutError):
                await asyncio.wait_for(due.wait(), BOARD_SECONDS)

    async def act(self, ws, message):
        """One button on a screen. A lost answer is said to be lost and never tried again."""
        done, say = False, 'I can’t reach her right now.'
        try:
            result = await self.rpc(self.socket_path, 'console.act',
                                    {'do': message['do'], 'id': message['on'], 'text': message['text']}, TURN_SECONDS)
            done, say = result.get('done') is True, str(result.get('say') or '')[:1000]
        except IPCFailure as exc:
            if exc.uncertain:
                say = 'I lost track of that one. Check before you try again.'
        with suppress(ConnectionClosed, TimeoutError):
            await self.emit(ws, t='acted', id=message['id'], done=done, say=say)
            if ws in self.board_due:
                self.board_due[ws].set()

    async def prepare_undo(self, ws, request_id, scope):
        try:
            if await self.probe() or not self.review_private:
                raise UndoRefused('private-posture-unavailable')
            asks = self.undo_asks.setdefault(ws, {})
            now = asyncio.get_running_loop().time()
            for key in [key for key, ask in asks.items() if now >= ask['deadline']]:
                del asks[key]
            if len(asks) >= 16:
                raise UndoRefused('review-bound-reached')
            started = asyncio.get_running_loop().time()
            result = await self.rpc(self.socket_path, 'undo.prepare', scope, TURN_SECONDS)
            snapshot = validate_undo(result)
            if await self.probe() or not self.review_private:
                raise UndoRefused('private-posture-unavailable')
            deadline = started + result['expires_in_s'] - result['age_s']
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise UndoRefused('lapsed')
            review_id = secrets.token_hex(16)
            # A new prepared selection invalidates prior pending cards on this connection.
            for old in asks.values():
                if old['state'] == 'pending':
                    old['state'] = 'stale'
            asks[review_id] = {'token': result['token'], 'digest': result['ask_sha256'],
                               'deadline': deadline, 'state': 'pending'}
            await self.emit(ws, t='reply', id=request_id, text='[UNDO REVIEW] Private review prepared; nothing applied.',
                            provenance='undo-review', attribution=[
                                'Producer: undo.prepare; non-model, no apply dispatched.',
                                'Ask digest: ' + result['ask_sha256'] +
                                '; journal prefix correlation only, no operation/event ID supplied.'], undo_review={
                                'review_id': review_id, 'snapshot': snapshot,
                                'ask_sha256': result['ask_sha256'], 'prepared_at': result['prepared_at'],
                                'age_s': result['age_s'] + asyncio.get_running_loop().time() - started,
                                'remaining_s': remaining})
        except UndoRefused as exc:
            await self.emit(ws, t='reply', id=request_id, error='Undo review: ' + str(exc) + '; no apply dispatched.')

    async def decide_undo(self, ws, message):
        try:
            asks = self.undo_asks.get(ws, {})
            ask = asks.get(message['review_id'])
            if ask is None:
                raise UndoRefused('no ask is selected')
            if ask['state'] != 'pending':
                raise UndoRefused('already-answered' if ask['state'] in {'answered', 'unknown'} else ask['state'])
            if message['ask_sha256'] != ask['digest']:
                ask['state'] = 'stale'
                raise UndoRefused('stale')
            if await self.probe() or not self.review_private:
                raise UndoRefused('private-posture-unavailable')
            if asyncio.get_running_loop().time() >= ask['deadline']:
                ask['state'] = 'lapsed'
                raise UndoRefused('lapsed')
            # Spend before any await to the effect path. Never re-arm on failure or timeout.
            ask['state'] = 'answered'
            result = await self.rpc(self.socket_path, 'undo.apply',
                                    {'token': ask['token'], 'decision': message['decision']}, TURN_SECONDS)
            if (not isinstance(result, dict) or result.get('decision') != message['decision']
                    or result.get('ask_sha256') != ask['digest']
                    or type(result.get('undone')) is not int or not 0 <= result['undone'] <= 1
                    or not isinstance(result.get('problems'), list)
                    or message['decision'] == 'no' and (result['undone'] != 0 or result['problems'])):
                raise IPCFailure(uncertain=True)
            # No paths/problems echoed into persistent chat; detailed snapshot stays on the card only.
            await self.emit(ws, t='reply', id=message['id'], text='[UNDO REVIEW] ' +
                            ('declined; already answered.' if message['decision'] == 'no' else
                             f"daemon reports undone={result['undone']}, problems={len(result['problems'])}; already answered. ") +
                            'Ask digest: ' + ask['digest'] + '. Transport acknowledgement is not independent effect verification.',
                            provenance='undo-review')
        except UndoRefused as exc:
            await self.emit(ws, t='reply', id=message['id'], error='Undo review: ' + str(exc) + '.')
        except IPCFailure as exc:
            self.uncertain = self.uncertain or exc.uncertain
            await self.emit(ws, t='reply', id=message['id'], error='Undo review outcome unknown; no automatic replay.')
        except (ConnectionClosed, TimeoutError):
            pass
        except Exception:
            self.uncertain = True
            with suppress(ConnectionClosed, TimeoutError):
                await self.emit(ws, t='reply', id=message['id'], error='Undo review outcome unknown; no replay.')
        finally:
            self.busy = False

    async def hands_reply(self, ws, request_id, result, started):
        value = validate_hands(result)
        self.hands_asks.pop(ws, None)
        if value['ask']:
            ask = value['ask']
            remaining = ask['remaining_s'] - (asyncio.get_running_loop().time() - started)
            if remaining <= 0:
                value['ask'] = None
            else:
                review = secrets.token_hex(16)
                self.hands_asks[ws] = {'token': result['ask']['token'], 'digest': ask['digest'],
                                      'review_id': review, 'deadline': started + result['ask']['remaining_s']}
                ask.update(review_id=review, remaining_s=remaining)
        await self.emit(ws, t='reply', id=request_id, hands=value)

    async def hands_control(self, ws, message):
        started = asyncio.get_running_loop().time()
        try:
            if await self.probe() or not self.review_private:
                raise ValueError('private-posture-unavailable')
            action = message['action']
            params = {'action': action}
            if action == 'answer':
                ask = self.hands_asks.pop(ws, None)  # terminal before dispatch; no retry on uncertainty
                if (not ask or ask['review_id'] != message['review_id'] or ask['digest'] != message['digest']
                        or started >= ask['deadline']):
                    raise ValueError('stale-or-expired-hands-selection')
                params.update(token=ask['token'], digest=ask['digest'], decision=message['decision'])
            result = await self.rpc(self.socket_path, 'hands.request', params, TURN_SECONDS)
            await self.hands_reply(ws, message['id'], result, started)
        except IPCFailure as exc:
            self.uncertain = self.uncertain or exc.uncertain
            self.hands_asks.pop(ws, None)
            await self.emit(ws, t='reply', id=message['id'], hands_error='Hands unavailable/outcome unknown; inspect sidebar journal; no replay.')
        except Exception:
            self.hands_asks.pop(ws, None)
            await self.emit(ws, t='reply', id=message['id'], hands_error='Hands request refused; no usable private selection or backend contract.')
        finally:
            self.busy = False

    async def turn(self, ws, message):
        request_id = message['id']
        self.observation_n += 1
        observation = f'{self.observation_prefix}:{self.observation_n}'
        notes = attribution({}, {}, message['text'], observation)
        for ask in self.undo_asks.get(ws, {}).values():
            if ask['state'] == 'pending':
                ask['state'] = 'stale'  # any new chat input invalidates the selected act
        try:
            if message['text'].lower().startswith('hands '):
                self.hands_asks.pop(ws, None)
                started = asyncio.get_running_loop().time()
                if await self.probe() or not self.review_private:
                    await self.emit(ws, t='reply', id=request_id, hands_error='Hands requires private ready posture; no dispatch.')
                    return
                # Prove the new mount exists before sending typed hands text. An old backend
                # must never interpret this as a model prompt or paid fallback.
                status = await self.rpc(self.socket_path, 'hands.request', {'action': 'status'}, PROBE_SECONDS)
                validate_hands(status)
                result = await self.rpc(self.socket_path, 'console.say',
                    {'text': message['text'], 'speak': False, 'history_limit': 1}, TURN_SECONDS)
                try:
                    await self.hands_reply(ws, request_id, result.get('hands'), started)
                except (ValueError, TypeError):
                    await self.emit(ws, t='reply', id=request_id, hands_error='Hands backend unavailable or invalid; no fabricated receipt.')
                return
            scope = undo_scope(message['text'])
            if scope is not None:
                await self.prepare_undo(ws, request_id, scope)
                return
            registry_reply = capability_boundary(message['text'])
            if registry_reply is not None:
                await self.emit(ws, t='reply', id=request_id, text=registry_reply,
                                provenance='bridge-registry', via='bridge-registry',
                                attribution=[
                                    f'Bridge observation: {observation} (not a durable journal receipt).',
                                    'Source: fixed bridge capability registry; no model generation.',
                                    'Operation/message journal: not applicable; no console.say sent.',
                                    'No daemon execution, runtime-readiness check or approval occurred.',
                                ])
                return
            problem = await self.probe()
            if problem:
                await self.emit(ws, t='reply', id=request_id, error=problem, attribution=notes)
                await self.emit(ws, t='state', name='offline', reason=problem)
                return
            await self.emit(ws, t='state', name='thinking')
            # Browser session/history are display context ONLY. The daemon owns conversation
            # and authority. No arbitrary method, speaker, hand, consent or speech flag passes.
            result = await self.rpc(self.socket_path, 'console.say', {
                'text': message['text'], 'speak': False, 'history_limit': 1,
            }, TURN_SECONDS)
            reply = reply_message(result, request_id)
            notes = attribution(result, reply, message['text'], observation)
            reply['attribution'] = notes
            await self.emit(ws, **reply)
            await self.emit(ws, t='state', name='idle')
        except IPCFailure as exc:
            self.uncertain = self.uncertain or exc.uncertain
            if message['text'].lower().startswith('hands '):
                await self.emit(ws, t='reply', id=request_id, hands_error='Hands outcome unknown; no replay. Inspect journal.')
                return
            with suppress(ConnectionClosed, TimeoutError):
                await self.emit(ws, t='reply', id=request_id, attribution=notes,
                                error=('Outcome unknown; daemon may have processed the turn. '
                                   'Inspect its conversation before restarting this bridge. No replay.'
                                   if exc.uncertain else 'Daemon unavailable; no turn sent.'))
                await self.emit(ws, t='state', name='offline')
        except (ConnectionClosed, TimeoutError):
            pass  # Connection loss is NOT a reason to replay a completed or pending turn.
        except Exception:
            if message['text'].lower().startswith('hands '):
                self.hands_asks.pop(ws, None)
                await self.emit(ws, t='reply', id=request_id, hands_error='Hands backend contract unavailable; no replay.')
                return
            # Unexpected bridge failures are visible and never become an implicit retry.
            self.uncertain = True
            with suppress(ConnectionClosed, TimeoutError):
                await self.emit(ws, t='reply', id=request_id, attribution=notes,
                                error='Bridge failure; outcome unknown. Inspect daemon conversation; no replay.')
                await self.emit(ws, t='state', name='offline')
        finally:
            self.busy = False

    async def handle(self, ws):
        if len(self.clients) >= MAX_CLIENTS:
            await ws.close(code=1013)
            return
        self.clients.add(ws)
        monitor = event_task = board_task = None
        last_id = 0
        try:
            raw = await asyncio.wait_for(ws.recv(), 5)
            hello = json.loads(raw)
            if (not isinstance(raw, str) or not isinstance(hello, dict)
                    or hello.get('t') != 'hello' or type(hello.get('v')) is not int
                    or hello['v'] != 1 or hello.get('client') != 'console'):
                await self.emit(ws, t='bye', reason='Expected console hello protocol v1.')
                return
            problem = await self.probe()
            if problem:
                await self.emit(ws, t='state', name='offline', reason=problem)
                await ws.close(code=1013, reason='Daemon not live-ready; reconnect later')
                return
            await self.emit(ws, t='hello-ok', v=1, name='elaria-daemon (text only)',
                            capabilities=['text', 'state', 'capture.levels', 'capture.state'], simulate=False)
            await self.emit(ws, t='state', name=('offline' if self.uncertain else
                                                'thinking' if self.busy else 'idle'))
            event_task = asyncio.create_task(self.events(ws))
            monitor = asyncio.create_task(self.health(ws))
            self.looking[ws], self.board_due[ws] = {'view': 'chat', 'person': ''}, asyncio.Event()
            board_task = asyncio.create_task(self.boards(ws))
            async for raw in ws:
                message = json.loads(raw)
                if isinstance(raw, str) and isinstance(message, dict) and 'command' in message:
                    if not valid_draft_command(message):
                        await ws.close(code=1008, reason='Invalid console command')
                        return
                    if ws not in self.draft_ready or self.busy or self.uncertain:
                        await self.emit(ws, t='draft-command-result', draft_id=message['draft_id'],
                                        status='refused')
                        continue
                    self.busy = True
                    task = asyncio.create_task(self.draft_command(ws, message))
                    self.turns.add(task)
                    task.add_done_callback(self.turns.discard)
                    continue
                if isinstance(raw, str) and isinstance(message, dict) and message.get('t') in ('look', 'act'):
                    if not (valid_look if message['t'] == 'look' else valid_act)(message):
                        await self.emit(ws, t='bye', reason='Invalid screen message.')
                        return
                    if message['t'] == 'look':
                        self.looking[ws] = {'view': message['view'], 'person': message['person']}
                        self.board_due[ws].set()
                        continue
                    if message['id'] > last_id:     # each press once
                        last_id = message['id']
                        task = asyncio.create_task(self.act(ws, message))
                        self.turns.add(task)
                        task.add_done_callback(self.turns.discard)
                    continue
                if (not isinstance(raw, str) or not isinstance(message, dict)
                        or message.get('t') not in {'send', 'undo-decision', 'hands-control'} or type(message.get('id')) is not int
                        or not 0 < message['id'] <= 2**53 - 1):
                    await self.emit(ws, t='bye', reason='Invalid §5 send message.')
                    return
                request_id = message['id']
                problem = (validate_send(message) if message['t'] == 'send' else
                           None if set(message) == {'t', 'id', 'review_id', 'ask_sha256', 'decision'}
                           and isinstance(message.get('review_id'), str)
                           and isinstance(message.get('ask_sha256'), str)
                           and message.get('decision') in ('yes', 'no')
                           else 'Invalid review decision; no dispatch.')
                if message['t'] == 'hands-control':
                    simple = set(message) == {'t', 'id', 'action'} and message.get('action') in ('status', 'open', 'close')
                    answer = (set(message) == {'t', 'id', 'action', 'review_id', 'digest', 'decision'}
                              and message.get('action') == 'answer'
                              and isinstance(message.get('review_id'), str) and isinstance(message.get('digest'), str)
                              and message.get('decision') in ('allow-once', 'allow-always', 'deny'))
                    problem = None if simple or answer else 'Invalid hands control; no dispatch.'
                if request_id <= last_id:
                    problem = 'Duplicate or stale ID; no replay sent.'
                last_id = max(last_id, request_id)
                if self.busy:
                    problem = 'A turn is still in progress; no second turn sent.'
                if self.uncertain:
                    problem = 'Previous outcome unknown. Inspect daemon conversation before restarting bridge.'
                if problem:
                    await self.emit(ws, t='reply', id=request_id, **({'hands_error': problem}
                                    if message['t'] == 'hands-control' else {'error': problem}))
                    continue
                self.busy = True
                task = asyncio.create_task(self.turn(ws, message) if message['t'] == 'send'
                                           else self.hands_control(ws, message) if message['t'] == 'hands-control'
                                           else self.decide_undo(ws, message))
                self.turns.add(task)
                task.add_done_callback(self.turns.discard)
        except (json.JSONDecodeError, UnicodeError, ValueError, RecursionError):
            with suppress(ConnectionClosed, TimeoutError):
                await self.emit(ws, t='bye', reason='Invalid JSON/protocol message.')
        except (ConnectionClosed, TimeoutError):
            pass
        finally:
            tasks = [task for task in (monitor, event_task, board_task) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.clients.discard(ws)
            self.undo_asks.pop(ws, None)
            self.hands_asks.pop(ws, None)
            self.looking.pop(ws, None)
            self.board_due.pop(ws, None)
            # Do NOT cancel/replay the daemon turn when the browser disconnects.

    async def start(self):
        server = await serve(self.handle, '127.0.0.1', self.port,
                             process_request=self.process_request,
                             origins=[self.origin] if self.port else None,
                             compression=None, max_size=MAX_FRAME, max_queue=4,
                             ping_interval=10, ping_timeout=10, close_timeout=1,
                             logger=self.logger, server_header=None)
        self.port = server.sockets[0].getsockname()[1]
        return server

    async def shutdown(self):
        # Closing the IPC client doesn't guarantee daemon cancellation. No restart/replay.
        for task in list(self.turns):
            task.cancel()
        await asyncio.gather(*self.turns, return_exceptions=True)
