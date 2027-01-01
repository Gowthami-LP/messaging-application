"""Centralized logging configuration for backend and frontend activities."""

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from app.config.settings import settings

LOGGER_NAME = "pulsechat"

_SENSITIVE_KEYS = {
    "password",
    "current_password",
    "new_password",
    "confirm_password",
    "otp",
    "token",
    "access_token",
    "refresh_token",
    "flow_token",
    "recovery_token",
    "authorization",
    "answer",
    "answers",
}


def sanitize_log_data(data: Any) -> Any:
    """Recursively redact sensitive fields before writing data to logs."""
    if isinstance(data, dict):
        return {
            key: "[REDACTED]"
            if str(key).lower() in _SENSITIVE_KEYS
            else sanitize_log_data(value)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [sanitize_log_data(item) for item in data]
    return data


def configure_logging() -> logging.Logger:
    """Configure rotating file and console handlers for the application logger."""
    logger = logging.getLogger(LOGGER_NAME)
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    try:
        log_path = Path(settings.LOG_FILE)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        logger.warning(
            "Could not initialize file log handler for %s",
            settings.LOG_FILE,
            exc_info=True,
        )

    return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return the application logger or a named child logger."""
    base = logging.getLogger(LOGGER_NAME)
    if not base.handlers:
        configure_logging()
    return base if not name else base.getChild(name)


def log_activity(
    action: str,
    *,
    source: str = "backend",
    user_id: str | None = None,
    details: dict[str, Any] | None = None,
    level: int = logging.INFO,
) -> None:
    """Record a structured, redacted activity entry in the centralized log."""
    payload: dict[str, Any] = {
        "source": source,
        "action": action,
    }
    if user_id:
        payload["user_id"] = user_id
    if details:
        payload["details"] = sanitize_log_data(details)
    get_logger("activity").log(level, json.dumps(payload, default=str))
