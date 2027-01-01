from collections import defaultdict, deque
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config.settings import settings
from app.utils import auth_helpers


def test_generate_otp_is_six_digits():
    otp = auth_helpers.generate_otp()

    assert len(otp) == 6
    assert otp.isdigit()


def test_otp_hash_is_bound_to_secret_user_and_purpose(monkeypatch):
    monkeypatch.setattr(settings, "OTP_PEPPER", "test-pepper")
    expected = auth_helpers.hash_otp("123456", "user-1", "verify")

    assert auth_helpers.hash_otp("123456", "user-1", "verify") == expected
    assert auth_helpers.hash_otp("123456", "user-2", "verify") != expected
    assert auth_helpers.hash_otp("123456", "user-1", "reset") != expected
    assert auth_helpers.hash_otp("654321", "user-1", "verify") != expected


def test_generated_tokens_are_random_and_hashes_are_deterministic():
    first = auth_helpers.generate_token()
    second = auth_helpers.generate_token()

    assert first != second
    assert auth_helpers.hash_token(first) == auth_helpers.hash_token(first)
    assert auth_helpers.hash_token(first) != first


def test_normalize_answer_ignores_case_and_extra_whitespace():
    assert auth_helpers.normalize_answer("  New   YORK ") == "new york"


@pytest.mark.parametrize(
    "password",
    ["short1!", "lowercase1!", "UPPERCASE1!", "NoDigit!!", "NoSymbol123"],
)
def test_check_password_strength_rejects_missing_requirements(password):
    with pytest.raises(ValueError):
        auth_helpers.check_password_strength(password)


def test_check_password_strength_counts_utf8_bytes():
    password = "A" * 36 + "é" * 19

    with pytest.raises(ValueError, match="72 bytes"):
        auth_helpers.check_password_strength(password)


def test_check_password_strength_accepts_valid_password():
    password = "GoodPass1!"

    assert auth_helpers.check_password_strength(password) == password


def test_rate_limit_blocks_excess_requests_and_expires_old_hits(
    monkeypatch,
):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(auth_helpers, "_hits", defaultdict(deque))
    clock = iter([100.0, 101.0, 101.0, 161.0])
    monkeypatch.setattr(auth_helpers.time, "monotonic", lambda: next(clock))
    dependency = auth_helpers.rate_limit(limit=2, window=60)
    request = SimpleNamespace(
        client=SimpleNamespace(host="test-client"),
        url=SimpleNamespace(path="/test-rate-limit"),
    )

    dependency(request)
    dependency(request)
    with pytest.raises(HTTPException) as error:
        dependency(request)
    assert error.value.status_code == 429

    dependency(request)


def test_rate_limit_is_disabled_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    dependency = auth_helpers.rate_limit(limit=1)
    request = SimpleNamespace(
        client=SimpleNamespace(host="test-client"),
        url=SimpleNamespace(path="/disabled-rate-limit"),
    )

    dependency(request)
    dependency(request)
