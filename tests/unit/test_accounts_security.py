"""Password policy, hashing and the per-account login throttle."""
import pytest

from modules import security as S


@pytest.mark.parametrize("pw,expected", [("short", "too_short"), (None, "too_short"), ("password123", "too_common"), ("aaaaaaaaaa", "too_common"),
                                         ("x" * 129, "too_long"), ("Tr0ub4dor&3", None), ("correct horse battery", None)])
def test_password_policy(pw, expected):
    assert S.password_problem(pw) == expected


def test_password_must_not_equal_email_name_or_local_part():
    assert S.password_problem("asha.kumar@example.com", "asha.kumar@example.com") == "too_similar"
    assert S.password_problem("ashakumar", "ashakumar@example.com") == "too_similar"
    assert S.password_problem("Asha Kumar!", "x@example.com", "asha kumar!") == "too_similar"


@pytest.mark.parametrize("raw,norm,ok", [("  Foo@Bar.COM ", "foo@bar.com", True), ("a@b", "a@b", False), ("no-at.com", "no-at.com", False),
                                         ("a b@c.com", "a b@c.com", False), (None, "", False), ("ａ@bar.com", "a@bar.com", True)])
def test_email_normalisation_and_validation(raw, norm, ok):
    assert S.normalize_email(raw) == norm and S.valid_email(norm) is ok


def test_hash_is_salted_and_verifies():
    a, b = S.hash_password("secret-pass-1"), S.hash_password("secret-pass-1")
    assert a != b and a.startswith("scrypt:") and "secret-pass-1" not in a
    assert S.check_password(a, "secret-pass-1") and not S.check_password(a, "secret-pass-2")
    assert not S.check_password(None, "anything") and not S.check_password(a, None)      # unknown account / bad input never passes


def test_login_throttle_locks_then_expires_and_resets():
    now = [0.0]
    t = S.LoginThrottle(max_fails=3, window=100, clock=lambda: now[0])
    for _ in range(2):
        t.failure("k")
    assert t.blocked_for("k") == 0
    t.failure("k")
    assert 0 < t.blocked_for("k") <= 101 and t.blocked_for("other") == 0
    now[0] = 101
    assert t.blocked_for("k") == 0                                  # window passed
    for _ in range(3):
        t.failure("k")
    t.success("k")
    assert t.blocked_for("k") == 0
