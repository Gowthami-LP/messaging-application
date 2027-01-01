"""OTP, token and answer helpers, password rules and a small rate limiter."""

import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.config.settings import settings


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(otp: str, user_id: str, purpose: str) -> str:
    message = f"{purpose}:{user_id}:{otp}".encode()
    return hmac.new(settings.OTP_PEPPER.encode(), message, hashlib.sha256).hexdigest()


def generate_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_answer(answer: str) -> str:
    return " ".join(answer.strip().casefold().split())


def check_password_strength(password: str) -> str:
    if len(password.encode("utf-8")) > 72:
        raise ValueError("Password must be at most 72 bytes")
    rules = (r"[A-Z]", r"[a-z]", r"\d", r"[^A-Za-z0-9]")
    if len(password) < 8 or not all(re.search(rule, password) for rule in rules):
        raise ValueError(
            "Password needs 8+ characters with upper case, lower case, "
            "a number and a symbol"
        )
    return password


# In memory, per server process.
_hits: dict[str, deque] = defaultdict(deque)


def rate_limit(limit: int, window: int = 60):
    def dependency(request: Request) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        host = request.client.host if request.client else "unknown"
        hits = _hits[f"{host}:{request.url.path}"]
        now = time.monotonic()
        while hits and hits[0] <= now - window:
            hits.popleft()
        if len(hits) >= limit:
            raise HTTPException(429, "Too many requests. Try again in a minute.")
        hits.append(now)

    return dependency
