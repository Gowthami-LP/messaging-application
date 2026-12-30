import json
import logging

from app.utils.logging_config import LOGGER_NAME, log_activity, sanitize_log_data


def test_sanitize_log_data_redacts_sensitive_fields():
    payload = {
        "username": "alice",
        "password": "secret",
        "nested": {"otp": "123456", "access_token": "abc", "note": "ok"},
        "items": [{"refresh_token": "xyz"}],
    }
    cleaned = sanitize_log_data(payload)

    assert cleaned["username"] == "alice"
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["nested"]["otp"] == "[REDACTED]"
    assert cleaned["nested"]["access_token"] == "[REDACTED]"
    assert cleaned["nested"]["note"] == "ok"
    assert cleaned["items"][0]["refresh_token"] == "[REDACTED]"


def test_log_activity_emits_structured_json(caplog):
    with caplog.at_level(logging.INFO, logger=f"{LOGGER_NAME}.activity"):
        log_activity(
            "message_sent",
            user_id="user-1",
            details={"receiver_id": "user-2", "password": "secret"},
        )

    assert len(caplog.records) == 1
    entry = json.loads(caplog.records[0].getMessage())
    assert entry["source"] == "backend"
    assert entry["action"] == "message_sent"
    assert entry["user_id"] == "user-1"
    assert entry["details"]["receiver_id"] == "user-2"
    assert entry["details"]["password"] == "[REDACTED]"
