import json
import logging
from types import SimpleNamespace

import pytest

from modules import alerts as A


def assessment(emergency=True, level="High", kind="cardiac"):
    return SimpleNamespace(emergency=emergency, level=level, emergency_kind=kind)


class Spy:
    def __init__(self, external, ok=True, boom=False):
        self.name, self.external, self.ok, self.boom, self.events = "spy", external, ok, boom, []

    def notify(self, event):
        if self.boom:
            raise RuntimeError("down")
        self.events.append(event)
        return self.ok


def test_event_is_deidentified(cfg):
    ev = A.make_event("session-123", "High", "cardiac", "ta", "IN", cfg.secret_key)
    assert "session-123" not in json.dumps(ev) and len(ev["session"]) == 12
    assert set(ev) == {"type", "session", "level", "kind", "language", "country", "ts"}
    assert A.make_event("session-123", "High", None, "ta", "IN", cfg.secret_key)["session"] == ev["session"]
    assert "location" in A.make_event("s", "High", None, "en", "IN", "k", (13.08271, 80.27071))
    assert A.make_event("s", "High", None, "en", "IN", "k", (13.08271, 80.27071))["location"] == {"lat": 13.083, "lng": 80.271}


def test_fires_once_and_only_for_emergencies(cfg):
    spy = Spy(False)
    svc = A.AlertService(cfg, [spy])
    st = {"language": "en"}
    assert not svc.maybe_notify("s", st, assessment(False, "Medium"), "IN")
    assert svc.maybe_notify("s", st, assessment(), "IN") and st["emergency_notified"]
    assert not svc.maybe_notify("s", st, assessment(), "IN")
    assert len(spy.events) == 1


def test_external_notifier_requires_consent(cfg):
    log_spy, ext = Spy(False), Spy(True)
    svc = A.AlertService(cfg, [log_spy, ext])
    svc.maybe_notify("s", {"language": "en"}, assessment(), "IN")
    assert len(log_spy.events) == 1 and ext.events == []
    svc.maybe_notify("s2", {"language": "en", "consent_alerts": True}, assessment(), "IN")
    assert len(ext.events) == 1


def test_location_only_with_location_consent(cfg):
    ext = Spy(True)
    svc = A.AlertService(cfg, [ext])
    svc.maybe_notify("s", {"language": "en", "consent_alerts": True}, assessment(), "IN", (13.0, 80.0))
    assert "location" not in ext.events[0]
    svc.maybe_notify("s2", {"language": "en", "consent_alerts": True, "consent_location": True}, assessment(), "IN", (13.0, 80.0))
    assert "location" in ext.events[1]


def test_broken_notifier_never_raises(cfg):
    svc = A.AlertService(cfg, [Spy(False, boom=True), Spy(False)])
    st = {"language": "en"}
    assert svc.maybe_notify("s", st, assessment(), "IN") is True and st["emergency_notified"]


def test_default_notifier_logs_without_phi(cfg, caplog):
    svc = A.AlertService(cfg)
    with caplog.at_level(logging.WARNING):
        svc.maybe_notify("s", {"language": "ta"}, assessment(), "IN")
    assert "EMERGENCY ALERT" in caplog.text and "level=High" in caplog.text


def test_webhook_signed_and_https_only(cfg):
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        seen["req"], seen["timeout"] = req, timeout
        return Resp()

    n = A.WebhookNotifier("https://example.org/hook", "secret", allow_http=True, opener=opener)
    ev = A.make_event("s", "High", "cardiac", "en", "IN", "k")
    assert n.notify(ev)
    body = seen["req"].data
    import hashlib, hmac
    assert seen["req"].headers["X-signature"] == "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert json.loads(body)["level"] == "High" and seen["timeout"] == A.TIMEOUT
    assert not A.WebhookNotifier("ftp://x.org/h", "s", opener=opener).notify(ev)
    assert not A.WebhookNotifier("http://example.org/h", "s", allow_http=False, opener=opener).notify(ev)
    assert not A.WebhookNotifier("https://127.0.0.1/h", "s", opener=opener).notify(ev)
    assert not A.WebhookNotifier("", "s", opener=opener).notify(ev)


def test_webhook_retries_then_gives_up(monkeypatch):
    calls = []
    monkeypatch.setattr(A.time, "sleep", lambda s: None)

    def opener(req, timeout):
        calls.append(1)
        raise A.error.URLError("down")

    assert not A.WebhookNotifier("https://example.org/h", "s", allow_http=True, opener=opener).notify(A.make_event("s", "High", None, "en", "IN", "k"))
    assert len(calls) == A.RETRIES + 1


def test_email_notifier(cfg, monkeypatch):
    sent = []

    class Smtp:
        def __init__(self, host, port, timeout): sent.append(("conn", host, port))
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): sent.append("tls")
        def login(self, u, p): sent.append("login")
        def send_message(self, m): sent.append(m)

    c = type(cfg)(**{**cfg.__dict__, "alert_smtp_host": "smtp.example.org", "alert_email_to": "doc@example.org", "alert_smtp_user": "u"})
    assert A.EmailNotifier(c, Smtp).notify(A.make_event("s", "High", "cardiac", "en", "IN", "k"))
    msg = sent[-1]
    assert "tls" in sent and "login" in sent and msg["To"] == "doc@example.org"
    assert "symptom" not in msg.get_content().lower().replace("no clinical", "")
    assert not A.EmailNotifier(cfg, Smtp).notify(A.make_event("s", "High", None, "en", "IN", "k"))       # not configured


def test_build_notifiers(cfg):
    assert [n.name for n in A.build_notifiers(cfg)] == ["log"]
    c = type(cfg)(**{**cfg.__dict__, "alert_notifier": "webhook", "alert_webhook_url": "https://example.org/h"})
    assert [n.name for n in A.build_notifiers(c)] == ["log", "webhook"]
