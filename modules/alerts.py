"""Emergency alert hook: a pluggable notifier for "a patient's assessment is an emergency".

* The default notifier only **logs** (no PHI: the event carries a short pseudonymous session tag, the level, the
  language and the country -- never symptoms, names or documents).
* ``webhook`` / ``email`` notifiers send the same minimal event to a clinic/caregiver system and run **only when the
  patient has given explicit consent** for this session (``state["consent_alerts"]``); the log notifier always runs.
* An alert fires at most once per session (``state["emergency_notified"]``) so retries never spam anyone.
* Failures never propagate into the patient's response (the emergency banner is shown regardless).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import smtplib
import socket
import time
from email.message import EmailMessage
from typing import Any, Protocol
from urllib import error, parse, request

from config import Config

log = logging.getLogger(__name__)
TIMEOUT = 6
RETRIES = 2


class Notifier(Protocol):
    """Anything with ``notify(event) -> bool`` can be plugged in."""

    name: str
    external: bool

    def notify(self, event: dict[str, Any]) -> bool: ...


def make_event(session_id: str, level: str, kind: str | None, language: str, country: str, secret: str,
               location: tuple[float, float] | None = None) -> dict[str, Any]:
    """The minimal, de-identified event.  ``location`` is included only if the caller passes it (patient shared it)."""
    tag = hmac.new(secret.encode(), session_id.encode(), hashlib.sha256).hexdigest()[:12]
    ev = {"type": "emergency_assessment", "session": tag, "level": level, "kind": kind or "unspecified", "language": language,
          "country": country, "ts": int(time.time())}
    if location is not None:
        ev["location"] = {"lat": round(location[0], 3), "lng": round(location[1], 3)}      # ~100 m precision is enough
    return ev


class LogNotifier:
    name, external = "log", False

    def notify(self, event: dict[str, Any]) -> bool:
        log.warning("EMERGENCY ALERT session=%s level=%s kind=%s lang=%s country=%s", event["session"], event["level"], event["kind"],
                    event["language"], event["country"])
        return True


def _public_https(url: str, allow_http: bool) -> bool:
    """Refuse non-HTTPS and private/loopback targets (SSRF guard) unless explicitly allowed for local testing."""
    u = parse.urlparse(url)
    if u.scheme not in ("https",) + (("http",) if allow_http else ()) or not u.hostname:
        return False
    if allow_http:
        return True
    try:
        for info in socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except (socket.gaierror, ValueError):
        return False
    return True


class WebhookNotifier:
    """POSTs the event as JSON, signed with HMAC-SHA256 (``X-Signature``) so the receiver can verify the sender."""

    name, external = "webhook", True

    def __init__(self, url: str, secret: str, allow_http: bool = False, opener: Any = None) -> None:
        self.url, self.secret, self.allow_http = url, secret, allow_http
        self._open = opener or request.urlopen

    def notify(self, event: dict[str, Any]) -> bool:
        if not self.url or not _public_https(self.url, self.allow_http):
            log.error("alert webhook refused: URL missing, not HTTPS, or points to a private address")
            return False
        body = json.dumps(event, separators=(",", ":")).encode()
        sig = hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        req = request.Request(self.url, data=body, method="POST",
                              headers={"Content-Type": "application/json", "X-Signature": f"sha256={sig}", "User-Agent": "voice-health-ai/alerts"})
        for attempt in range(RETRIES + 1):
            try:
                with self._open(req, timeout=TIMEOUT) as resp:                          # noqa: S310 - scheme checked above
                    if 200 <= resp.status < 300:
                        return True
            except (error.URLError, TimeoutError, OSError) as exc:
                log.warning("alert webhook attempt %d failed: %s", attempt + 1, type(exc).__name__)
            time.sleep(0.4 * (2 ** attempt))
        return False


class EmailNotifier:
    name, external = "email", True

    def __init__(self, cfg: Config, smtp_factory: Any = None) -> None:
        self.cfg = cfg
        self._smtp = smtp_factory or smtplib.SMTP

    def notify(self, event: dict[str, Any]) -> bool:
        c = self.cfg
        if not (c.alert_smtp_host and c.alert_email_to):
            log.error("alert email not configured")
            return False
        msg = EmailMessage()
        msg["Subject"] = f"[Nivaran AI] Emergency-level assessment ({event['kind']})"
        msg["From"], msg["To"] = c.alert_email_from, c.alert_email_to
        msg.set_content("A patient's preliminary assessment reached the emergency level.\n\n"
                        f"Session tag: {event['session']}\nLevel: {event['level']}\nReason category: {event['kind']}\n"
                        f"Language: {event['language']}\nCountry: {event['country']}\n"
                        + (f"Approximate location: {event['location']['lat']}, {event['location']['lng']}\n" if "location" in event else "")
                        + "\nThis is an automated, preliminary alert -- not a diagnosis. No clinical details are included.")
        for attempt in range(RETRIES + 1):
            try:
                with self._smtp(c.alert_smtp_host, c.alert_smtp_port, timeout=TIMEOUT) as s:
                    s.starttls()
                    if c.alert_smtp_user:
                        s.login(c.alert_smtp_user, c.alert_smtp_password)
                    s.send_message(msg)
                return True
            except (smtplib.SMTPException, OSError) as exc:
                log.warning("alert email attempt %d failed: %s", attempt + 1, type(exc).__name__)
                time.sleep(0.4 * (2 ** attempt))
        return False


def build_notifiers(cfg: Config) -> list[Notifier]:
    """Always the log notifier, plus the configured external one."""
    out: list[Notifier] = [LogNotifier()]
    if cfg.alert_notifier == "webhook":
        out.append(WebhookNotifier(cfg.alert_webhook_url, cfg.secret_key, allow_http=cfg.debug or cfg.testing))
    elif cfg.alert_notifier == "email":
        out.append(EmailNotifier(cfg))
    return out


class AlertService:
    """Decides whether an alert is due and fans it out.  Never raises."""

    def __init__(self, cfg: Config, notifiers: list[Notifier] | None = None) -> None:
        self.cfg = cfg
        self.notifiers = notifiers if notifiers is not None else build_notifiers(cfg)

    def maybe_notify(self, session_id: str, state: dict[str, Any], assessment: Any, country: str,
                     location: tuple[float, float] | None = None) -> bool:
        """Fire once per session when the assessment is an emergency.  Mutates ``state['emergency_notified']``."""
        if not getattr(assessment, "emergency", False) or state.get("emergency_notified"):
            return False
        event = make_event(session_id, assessment.level, getattr(assessment, "emergency_kind", None), state.get("language", "en"), country,
                           self.cfg.secret_key, location if state.get("consent_location") else None)
        consent = bool(state.get("consent_alerts"))
        sent = False
        for n in self.notifiers:
            if n.external and not consent:
                continue
            try:
                sent = n.notify(event) or sent
            except Exception as exc:  # noqa: BLE001 - a broken notifier must never break the patient's emergency response
                log.error("notifier %s crashed: %s", n.name, type(exc).__name__)
        state["emergency_notified"] = True
        return sent
