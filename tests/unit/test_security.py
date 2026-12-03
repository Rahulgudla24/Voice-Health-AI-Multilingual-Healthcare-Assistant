import logging

import pytest

from modules import security as sec


def test_crypto_roundtrip_and_tamper(crypto):
    token = crypto.encrypt_text("காய்ச்சல் 2 days")
    assert "காய்ச்சல்" not in token
    assert crypto.decrypt_text(token) == "காய்ச்சல் 2 days"
    obj = {"a": [1, 2, {"b": "ಜ್ವರ"}]}
    assert crypto.decrypt_json(crypto.encrypt_json(obj)) == obj
    with pytest.raises(sec.CryptoError):
        crypto.decrypt_text(token[:-4] + "AAAA")


def test_crypto_wrong_key_fails():
    a, b = sec.Crypto(sec.Crypto.generate_key()), sec.Crypto(sec.Crypto.generate_key())
    with pytest.raises(sec.CryptoError):
        b.decrypt_bytes(a.encrypt_bytes(b"secret"))


def test_crypto_key_rotation():
    old, new = sec.Crypto.generate_key(), sec.Crypto.generate_key()
    token = sec.Crypto(old).encrypt_text("hello")
    rotated = sec.Crypto(f"{new},{old}")
    assert rotated.decrypt_text(token) == "hello"          # old data still readable
    assert sec.Crypto(new).decrypt_text(rotated.encrypt_text("x")) == "x"  # new key encrypts


def test_crypto_rejects_bad_key():
    with pytest.raises(sec.CryptoError):
        sec.Crypto("not-a-key")
    with pytest.raises(sec.CryptoError):
        sec.Crypto("")


def test_csrf_token_flow():
    s = {}
    token = sec.issue_csrf_token(s)
    assert sec.issue_csrf_token(s) == token
    assert sec.csrf_ok(s, token)
    assert not sec.csrf_ok(s, "wrong")
    assert not sec.csrf_ok(s, None)
    assert not sec.csrf_ok({}, token)


def test_parse_rate():
    assert sec.parse_rate("20/minute") == (20, 60)
    assert sec.parse_rate("5/10 seconds") == (5, 10)
    assert sec.parse_rate("100/hour") == (100, 3600)
    for bad in ("", "abc", "0/minute", "5/fortnight"):
        with pytest.raises(ValueError):
            sec.parse_rate(bad)


def test_rate_limiter_window():
    now = [0.0]
    rl = sec.RateLimiter(clock=lambda: now[0])
    assert all(rl.check("chat", "1.1.1.1", "3/minute")[0] for _ in range(3))
    ok, retry = rl.check("chat", "1.1.1.1", "3/minute")
    assert not ok and 1 <= retry <= 61
    assert rl.check("chat", "2.2.2.2", "3/minute")[0]        # other client unaffected
    assert rl.check("upload", "1.1.1.1", "3/minute")[0]      # other bucket unaffected
    now[0] = 61
    assert rl.check("chat", "1.1.1.1", "3/minute")[0]        # window slid


def test_security_headers():
    h = sec.security_headers(https=False)
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert "script-src 'self'" in h["Content-Security-Policy"] and "unsafe-inline" not in h["Content-Security-Policy"]
    assert h["X-Content-Type-Options"] == "nosniff" and h["X-Frame-Options"] == "DENY"
    assert "Strict-Transport-Security" not in h
    assert "Strict-Transport-Security" in sec.security_headers(https=True)
    assert "fonts.googleapis.com" in sec.security_headers(https=False, google_fonts=True)["Content-Security-Policy"]


def test_clean_text():
    assert sec.clean_text("  hi\x00 there\u202e ") == "hi there"
    assert sec.clean_text(123) == "" and sec.clean_text(None) == ""
    assert len(sec.clean_text("a" * 5000, 100)) == 100


def test_ids():
    assert sec.valid_id(sec.new_id())
    for bad in ("", "../etc/passwd", "a b", "x" * 100, None, 5):
        assert not sec.valid_id(bad)


def test_sanitize_filename():
    assert sec.sanitize_filename("../../etc/passwd") == "passwd"
    assert sec.sanitize_filename("C:\\Users\\x\\report.pdf") == "report.pdf"
    assert sec.sanitize_filename("a<b>|c?.png") == "a_b__c_.png"
    assert sec.sanitize_filename("...") == "file"
    assert sec.sanitize_filename(None) == "file"
    assert sec.sanitize_filename("x" * 300 + ".pdf").endswith(".pdf")
    assert len(sec.sanitize_filename("x" * 300 + ".pdf")) <= 80


def test_redacting_filter_and_log_event(caplog):
    logger = logging.getLogger("t.redact")
    logger.addFilter(sec.RedactingFilter())
    with caplog.at_level(logging.INFO, logger="t.redact"):
        logger.info("user mail a.b@example.com phone +91 98765 43210 said காய்ச்சல் இருக்கிறது")
        sec.log_event(logger, "chat_turn", language="ta", turns=3, text="I have chest pain!", flag=True)
    out = caplog.text
    assert "example.com" not in out and "98765" not in out and "காய்ச்சல்" not in out
    assert "language=ta" in out and "turns=3" in out and "text=<redacted>" in out
    assert "chest pain" not in out
