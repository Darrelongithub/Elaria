"""Async WhatsApp Cloud API transport for the Cloudflare deployment.

The async twin of ``alive.transport.WhatsAppCloudTransport``: same two
operations and no others, same 24h-window gate, same owner-only utility
templates, same atomic spend-before-HTTP ledgers, same Meta error mapping.
It differs only in mechanics forced by Workers Python — HTTP is an injected
async ``http_client`` (``(method, url, headers, json_body) -> (status,
payload)``; the entrypoint wires it to ``workers.fetch``), state lives in
D1 (``cf_store.CFStore``), and journaling goes to the injected logger
(structured stdout lines), never to a file.

Error classes mirror ``alive.transport`` by name and meaning so
``cf_outbox``/``cf_reminders`` handle outcomes identically; they are
separate classes because importing ``alive.transport`` would drag the
SQLite-backed store into the Worker import graph. Parity of the *mapping*
(status/code -> exception) is pinned by tests against both modules.
"""

from __future__ import annotations

import socket
from datetime import UTC, datetime
from urllib.parse import urlparse

from . import envelope as envelope_mod
from .cf_store import CFStore, iso_z
from .config import (
    EGRESS_ALLOWLIST,
    EST_TEMPLATE_COST_KES_CENTS,
    EST_TEMPLATE_COST_USD,
    GRAPH_API_VERSION,
    OUTSIDE_WINDOW_CODE,
    PLATFORM_BLOCKED_CODES,
    RATE_LIMIT_CODES,
    SERVICE_WINDOW_SECONDS,
    AliveConfig,
    AliveConfigError,
    normalise_e164,
)
from .templates import TemplateSpecError as _BaseTemplateSpecError
from .templates import resolve_template


class TransportError(RuntimeError):
    """Non-terminal WhatsApp Cloud API or transport error."""


class EgressRefused(TransportError):
    """Non-allowlisted host, forbidden recipient, cold free-form send, or
    unregistered template. No packet leaves."""


class OutsideServiceWindow(EgressRefused):
    """Free-form send outside the 24-hour customer service window."""


class TemplateSpecError(EgressRefused, _BaseTemplateSpecError):
    """Unregistered template or malformed parameters."""


class TemplateCapReached(TransportError):
    """Daily/monthly paid-template budget spent (or paid templates off)."""


class RetryableSendError(TransportError):
    """Meta definitely did not accept the message (rate limit, connection
    refused, DNS failure): safe to retry later."""


class ReplyCapReached(TransportError):
    """Free-form reply budget spent; refused before HTTP."""


class PlatformBlocked(TransportError):
    """Meta restricted the account/number. Terminal: stop sending."""


def assert_egress_allowed(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or host not in EGRESS_ALLOWLIST:
        raise EgressRefused(
            f"refusing to open HTTP to {url!r}: HTTPS egress allowlist is {EGRESS_ALLOWLIST}")
    return host


def raise_for_status(status: int, payload) -> None:
    """Meta error mapping. Parity with transport._raise_for_status."""
    if status < 400:
        return
    error = (payload or {}).get("error", {}) if isinstance(payload, dict) else {}
    code = error.get("code")
    subcode = error.get("error_subcode")
    details = ((error.get("error_data") or {}).get("details", "")
               if isinstance(error.get("error_data"), dict) else "")
    message = str(error.get("message", ""))
    detail_suffix = f" ({details})" if details else ""

    if code == OUTSIDE_WINDOW_CODE:
        raise OutsideServiceWindow(
            f"Meta refused free-form send (#131047, 24h window closed): {message}{detail_suffix}")
    if status == 429 or code in RATE_LIMIT_CODES:
        raise RetryableSendError(f"WhatsApp rate limit ({status}, code={code})")
    if status in (401, 403) or code in PLATFORM_BLOCKED_CODES or (
            "account" in message.lower() and "restrict" in message.lower()):
        raise PlatformBlocked(
            f"Meta refused ({status}, code={code}, subcode={subcode}): {message}{detail_suffix}")
    raise TransportError(
        f"WhatsApp API error ({status}, code={code}, subcode={subcode}): {message}{detail_suffix}")


def _extract_wamid(response: dict) -> str | None:
    try:
        return str(response["messages"][0]["id"])
    except (KeyError, IndexError, TypeError):
        return None


class CFWhatsAppTransport:
    """Free-form replies only inside an open 24h window; approved S-0 utility
    templates only to the single owner, reserved in D1 before HTTP."""

    def __init__(self, config: AliveConfig, *, store: CFStore, http_client, logger):
        self.config = config
        self.store = store
        self._http = http_client
        self._log = logger

    @property
    def name(self) -> str:
        return "whatsapp_cloud"

    def _base(self) -> str:
        phone_id = str(self.config.wa_phone_number_id or "").strip()
        if not phone_id or not phone_id.isdigit():
            raise TransportError(
                f"wa_phone_number_id must be a numeric Meta Phone Number ID, got {phone_id!r}")
        return f"https://graph.facebook.com/{GRAPH_API_VERSION}/{phone_id}/messages"

    async def _maybe_await(self, value):
        if hasattr(value, "__await__"):
            return await value
        return value

    async def _send(self, body: dict) -> dict:
        url = self._base()
        assert_egress_allowed(url)
        if not self.config.wa_token:
            raise TransportError("wa_token not provisioned")
        headers = {
            "Authorization": f"Bearer {self.config.wa_token}",
            "Content-Type": "application/json",
        }
        try:
            status, payload = await self._maybe_await(
                self._http("POST", url, headers, body))
        except (ConnectionRefusedError, socket.gaierror) as exc:
            # Parity with transport._default_http: refused/unresolvable means
            # no request left — definitely not accepted, safe to retry.
            raise RetryableSendError(f"WhatsApp unreachable: {exc}") from exc
        except Exception as exc:
            # Timeout, garbled reply, fetch abort: outcome unknown — the
            # outbox marks it unknown and never resends. (BaseException such
            # as a hard process kill propagates, leaving write-ahead rows
            # for the sweep to reconcile, exactly as a crash does.)
            raise TransportError(
                f"WhatsApp outcome unknown: {type(exc).__name__}") from exc
        raise_for_status(status, payload)
        return payload if isinstance(payload, dict) else {}

    async def _check_window(self, canonical_to: str, now: datetime) -> None:
        sender_hash = envelope_mod.from_hash(canonical_to, self.config.from_hash_salt)
        epoch = await self.store.window_epoch(sender_hash)
        if epoch is None:
            raise OutsideServiceWindow(
                "refusing free-form cold send: no open 24h customer service window "
                "for recipient (template or nothing outside 24h)")
        elapsed = int(now.timestamp()) - int(epoch)
        if not (0 <= elapsed < SERVICE_WINDOW_SECONDS):
            raise OutsideServiceWindow(
                f"refusing free-form session send: window opened {elapsed}s ago "
                f"(outside the {SERVICE_WINDOW_SECONDS}s / 24h window)")

    async def show_typing(self, message_id: str) -> None:
        """Blue ticks and "typing…" the moment a message lands. WhatsApp clears it
        after 25 s or with the reply. It says nothing, costs nothing and may fail."""
        await self._send({"messaging_product": "whatsapp", "status": "read", "message_id": str(message_id),
                          "typing_indicator": {"type": "text"}})

    async def send_service_reply(self, to_e164: str, text: str, *,
                                 now: datetime | None = None,
                                 attempt_key: str) -> dict:
        """Send an in-window free-form reply. ``attempt_key`` (outbox message
        id + claim fence) makes the spend reservation replay-safe."""
        if await self.store.platform_blocked():
            raise PlatformBlocked("line is blocked; owner action required")
        now = now or datetime.now(UTC)
        try:
            canonical_to = normalise_e164(to_e164)
        except AliveConfigError as exc:
            raise EgressRefused(str(exc)) from exc
        try:
            await self._check_window(canonical_to, now)
        except OutsideServiceWindow as exc:
            self._log("cold_freeform_refused", level="error", reason=str(exc),
                      at=iso_z(now))
            raise
        clean_text = str(text or "").strip()[:4096]
        if not clean_text:
            raise TransportError("refusing to send empty session reply")
        if not await self.store.reserve_service_reply(
                self.config.max_service_replies_per_day,
                self.config.max_service_replies_per_month, now, attempt_key):
            raise ReplyCapReached("free-form reply budget spent; nothing sent")
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": canonical_to,
            "type": "text",
            "text": {"preview_url": False, "body": clean_text},
        }
        self._log("service_attempt", at=iso_z(now))
        try:
            response = await self._send(body)
        except Exception:
            self._log("service_unknown", level="warn", at=iso_z(now))
            raise
        wamid = _extract_wamid(response)
        self._log("wa_session_reply_sent", wamid=wamid, in_24h_window=True,
                  cost_kes_cents_est=0, at=iso_z(now))
        return response

    async def send_utility_template(self, to_e164: str, template: str,
                                    params: list[str], *,
                                    now: datetime | None = None,
                                    attempt_key: str) -> dict:
        now = now or datetime.now(UTC)
        try:
            canonical_to = normalise_e164(to_e164)
        except AliveConfigError as exc:
            raise EgressRefused(str(exc)) from exc
        if canonical_to != self.config.owner_e164:
            raise EgressRefused(
                "utility templates may only be addressed to the single configured "
                "owner number; refusing")
        try:
            spec = resolve_template(template)
            body = spec.graph_send_payload(canonical_to, params)
        except _BaseTemplateSpecError as exc:
            raise TemplateSpecError(str(exc)) from exc
        if await self.store.platform_blocked():
            raise PlatformBlocked("line is blocked; owner action required")
        if not self.config.paid_templates_enabled:
            self._log("paid_templates_disabled", level="warn", template=spec.name,
                      at=iso_z(now))
            raise TemplateCapReached("paid templates are switched off")
        sent_counter = await self.store.count_today("templates", tier="T0", now=now)
        if sent_counter >= self.config.max_templates_per_day:
            self._log("template_cap_reached", level="warn", template=spec.name,
                      sent_today=sent_counter,
                      cap=self.config.max_templates_per_day, at=iso_z(now))
            raise TemplateCapReached(
                f"paid template cap reached ({sent_counter}/{self.config.max_templates_per_day} today)")
        attempt = await self.store.reserve_template(
            spec.name, self.config.max_templates_per_day,
            self.config.max_templates_per_month, now, attempt_key)
        if attempt is None:
            self._log("template_cap_reached", level="warn", template=spec.name,
                      cap=self.config.max_templates_per_day, at=iso_z(now))
            raise TemplateCapReached("daily or monthly template attempt cap reached")
        self._log("wa_template_attempt", attempt=attempt, template=spec.name,
                  kind=spec.kind, cost_usd_est=EST_TEMPLATE_COST_USD,
                  cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS, at=iso_z(now))
        try:
            response = await self._send(body)
            wamid = _extract_wamid(response)
            if not wamid:
                raise TransportError("Meta response missing message id; outcome unknown")
            await self.store.finish_template(attempt, "accepted", wamid)
            self._log("wa_template_sent", attempt=attempt, template=spec.name,
                      kind=spec.kind, wamid=wamid, cost_usd_est=EST_TEMPLATE_COST_USD,
                      cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS, at=iso_z(now))
            return response
        except Exception as exc:
            await self.store.finish_template(attempt, "unknown")
            if isinstance(exc, PlatformBlocked):
                await self.store.kv_set("platform_blocked", "1")
            self._log("template_unknown", level="error", attempt=attempt,
                      template=spec.name, at=iso_z(now))
            if isinstance(exc, TransportError):
                raise
            raise TransportError("template send outcome unknown") from exc
