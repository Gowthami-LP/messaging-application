import json
import logging
from unittest.mock import Mock

from app.utils import logging_config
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


def test_file_handler_initialization_warning_includes_exception_info(
    monkeypatch, tmp_path
):
    logger = Mock()
    logger.handlers = []

    get_logger = logging_config.logging.getLogger

    def get_test_logger(name=None):
        if name == LOGGER_NAME:
            return logger
        return get_logger(name)

    monkeypatch.setattr(logging_config.logging, "getLogger", get_test_logger)
    monkeypatch.setattr(
        logging_config,
        "RotatingFileHandler",
        Mock(side_effect=OSError("file handler unavailable")),
    )
    monkeypatch.setattr(
        logging_config.settings, "LOG_FILE", str(tmp_path / "app.log")
    )

    logging_config.configure_logging()

    assert logger.warning.call_args.kwargs["exc_info"] is True
