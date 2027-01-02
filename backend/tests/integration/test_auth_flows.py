"""Test signup, login, sessions, WebSocket authentication, and recovery."""

import base64
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pymongo import AsyncMongoClient, MongoClient
from pymongo.errors import PyMongoError
from starlette.websockets import WebSocketDisconnect

from app import main as app_main
from app.config.settings import settings
from app.database import mongodb
from app.routes import auth, chat
from app.services import email_service
from app.utils import dependencies

EMAIL = "testuser@example.com"
PASSWORD = "StrongPass@123"
NEW = "NewStrong@123"

ANSWERS = [
    {"question_id": 1, "answer": "Test Answer One"},
    {"question_id": 2, "answer": "Test Answer Two"},
    {"question_id": 3, "answer": "Test Answer Three"},
]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """Create an isolated MongoDB database for authentication tests."""
    probe = MongoClient(
        settings.MONGODB_URL,
        serverSelectionTimeoutMS=1000,
    )

    try:
        probe.admin.command("ping")
    except PyMongoError:
        pytest.skip("MongoDB is not running")

    database_name = f"auth_test_{uuid.uuid4().hex[:8]}"
    client = AsyncMongoClient(settings.MONGODB_URL)
    database = client[database_name]

    monkeypatch.setattr(mongodb, "client", client)
    monkeypatch.setattr(mongodb, "database", database)
    monkeypatch.setattr(dependencies, "database", database)
    monkeypatch.setattr(auth, "users_collection", database["users"])
    monkeypatch.setattr(chat, "users_collection", database["users"])

    async def no_pending(_):
        return None

    monkeypatch.setattr(chat, "mark_pending_delivered", no_pending)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))

    mails: list[str] = []

    monkeypatch.setattr(
        email_service,
        "deliver",
        lambda to, subject, body: mails.append(body),
    )

    with TestClient(app_main.app) as api:
        yield api, mails, probe[database_name]

    probe.drop_database(database_name)
    probe.close()


def code(mails):
    """Extract the latest six-digit OTP from the test email."""
    return mails[-1].split("Your code is ")[1][:6]


def login(api, password=PASSWORD, who=EMAIL):
    """Log in using an email address or username."""
    return api.post(
        "/auth/login",
        json={
            "username_or_email": who,
            "password": password,
        },
    )


def new_user(api, mails):
    """Register, verify, and log in a new test user."""
    body = {
        "username": "testuser",
        "email": EMAIL,
        "password": PASSWORD,
    }

    assert api.post("/auth/register", json=body).status_code == 201
    assert login(api).status_code == 403

    verification = {
        "email": EMAIL,
        "otp": code(mails),
    }

    assert api.post("/auth/verify-email", json=verification).status_code == 200

    return login(api).json()


def setup_questions(api, tokens, auth_headers):
    """Configure security questions for password recovery."""
    response = api.post(
        "/security/setup",
        json={"answers": ANSWERS},
        headers=auth_headers(tokens),
    )

    assert response.status_code == 200


def test_signup_login_refresh_logout(env, auth_headers):
    """Test registration, login, token rotation, WebSocket, and logout."""
    api, mails, database = env

    first = new_user(api, mails)

    assert first["security_setup_required"] is True
    assert database["users"].find_one()["password"].startswith("$2b$")
    assert login(api, who="testuser").status_code == 200

    profile = api.get("/auth/me", headers=auth_headers(first))
    assert profile.json()["email"] == EMAIL

    refresh_body = {
        "refresh_token": first["refresh_token"],
    }

    second = api.post(
        "/auth/refresh",
        json=refresh_body,
    ).json()

    assert (
        api.get(
            "/users/me",
            headers=auth_headers(second),
        ).status_code
        == 200
    )

    # Reusing the previous refresh token must revoke the session.
    assert (
        api.post(
            "/auth/refresh",
            json=refresh_body,
        ).status_code
        == 401
    )

    assert (
        api.get(
            "/users/me",
            headers=auth_headers(second),
        ).status_code
        == 401
    )

    third = login(api).json()

    ticket_response = api.post(
        "/auth/ws-ticket",
        headers=auth_headers(third),
    )

    assert ticket_response.status_code == 200

    ticket = ticket_response.json()["ticket"]

    with api.websocket_connect(f"/ws?ticket={ticket}") as socket:
        logout_response = api.post(
            "/auth/logout",
            headers=auth_headers(third),
        )

        assert logout_response.status_code == 200

        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()

    assert (
        api.get(
            "/auth/me",
            headers=auth_headers(third),
        ).status_code
        == 401
    )


def test_passkey_enrollment_and_passwordless_login(env, auth_headers, monkeypatch):
    """A signed-in user can enroll a passkey and later sign in without a password."""
    api, mails, database = env
    tokens = new_user(api, mails)
    headers = auth_headers(tokens)

    registration = api.post(
        "/auth/passkeys/register/options",
        headers=headers,
    )
    assert registration.status_code == 200
    challenge = registration.json()["challenge"]
    monkeypatch.setattr(
        auth,
        "verify_registration_response",
        lambda **_: SimpleNamespace(
            credential_id=b"credential-id",
            credential_public_key=b"public-key",
            sign_count=0,
        ),
    )
    registered = api.post(
        "/auth/passkeys/register/verify",
        headers=headers,
        json={
            "challenge": challenge,
            "credential": {"id": "Y3JlZGVudGlhbC1pZA", "response": {}},
        },
    )
    assert registered.status_code == 200
    assert (
        database["passkeys"].find_one(
            {"user_id": str(database["users"].find_one()["_id"])}
        )["public_key"]
        == b"public-key"
    )

    login_options = api.post("/auth/passkeys/login/options")
    assert login_options.status_code == 200
    login_challenge = login_options.json()["challenge"]
    monkeypatch.setattr(
        auth,
        "verify_authentication_response",
        lambda **_: SimpleNamespace(new_sign_count=1),
    )
    logged_in = api.post(
        "/auth/passkeys/login/verify",
        json={
            "challenge": login_challenge,
            "credential": {
                "id": base64.urlsafe_b64encode(b"credential-id").rstrip(b"=").decode(),
                "response": {},
            },
        },
    )
    assert logged_in.status_code == 200
    passkey_tokens = logged_in.json()
    profile = api.get("/auth/me", headers=auth_headers(passkey_tokens))
    assert profile.json()["email"] == EMAIL
    assert (
        api.post(
            "/auth/passkeys/login/verify",
            json={
                "challenge": login_challenge,
                "credential": {"id": "Y3JlZGVudGlhbC1pZA", "response": {}},
            },
        ).status_code
        == 401
    )


def test_forgot_reset_and_change_password(env, auth_headers):
    """Test password recovery and password change."""
    api, mails, _ = env

    tokens = new_user(api, mails)
    setup_questions(api, tokens, auth_headers)

    again = api.post(
        "/security/setup",
        json={"answers": ANSWERS},
        headers=auth_headers(tokens),
    )

    assert again.status_code == 400

    api.post(
        "/auth/forgot-password",
        json={"email": EMAIL},
    )

    otp = {
        "email": EMAIL,
        "otp": code(mails),
    }

    flow = api.post(
        "/auth/verify-reset-otp",
        json=otp,
    ).json()

    assert (
        api.post(
            "/auth/verify-reset-otp",
            json=otp,
        ).status_code
        == 400
    )

    def reset(token, password=NEW):
        body = {
            "recovery_token": token,
            "new_password": password,
            "confirm_password": password,
        }

        return api.post(
            "/auth/reset-password",
            json=body,
        ).status_code

    # Password reset must not skip security-answer verification.
    assert reset(flow["flow_token"]) == 400

    answers = {
        "flow_token": flow["flow_token"],
        "answers": ANSWERS,
    }

    wrong_answers = [answer | {"answer": "incorrect"} for answer in ANSWERS]

    bad_answers = answers | {"answers": wrong_answers}

    assert (
        api.post(
            "/auth/verify-security-answers",
            json=bad_answers,
        ).status_code
        == 400
    )

    recovery = api.post(
        "/auth/verify-security-answers",
        json=answers,
    ).json()

    recovery_token = recovery["recovery_token"]

    assert reset(recovery_token, PASSWORD) == 400
    assert reset(recovery_token) == 200
    assert reset(recovery_token, "Other@12345") == 400

    # The previous session must be invalidated after password reset.
    assert (
        api.get(
            "/auth/me",
            headers=auth_headers(tokens),
        ).status_code
        == 401
    )

    fresh = login(api, NEW).json()

    change = {
        "current_password": NEW,
        "new_password": "Updated@12345",
        "confirm_password": "Updated@12345",
    }

    response = api.post(
        "/auth/change-password",
        json=change,
        headers=auth_headers(fresh),
    )

    assert response.status_code == 200

    # Password change must invalidate the previous session.
    assert (
        api.get(
            "/auth/me",
            headers=auth_headers(fresh),
        ).status_code
        == 401
    )

    assert login(api, "Updated@12345").status_code == 200


def test_old_accounts_still_work_and_codes_lock(env):
    """Test backward compatibility and OTP attempt limits."""
    api, mails, database = env

    # An account created before email verification has no is_verified field.
    from app.utils.security import hash_password

    database["users"].insert_one(
        {
            "username": "old",
            "email": "old@example.com",
            "password": hash_password("x" * 8),
        }
    )

    assert (
        login(
            api,
            "x" * 8,
            "old@example.com",
        ).status_code
        == 200
    )

    body = {
        "username": "testuser",
        "email": EMAIL,
        "password": PASSWORD,
    }

    api.post("/auth/register", json=body)

    otp = code(mails)
    wrong_otp = f"{(int(otp) + 1) % 1000000:06d}"

    for _ in range(5):
        api.post(
            "/auth/verify-email",
            json={
                "email": EMAIL,
                "otp": wrong_otp,
            },
        )

    locked = api.post(
        "/auth/verify-email",
        json={
            "email": EMAIL,
            "otp": otp,
        },
    )

    assert locked.status_code == 400

    weak_password = api.post(
        "/auth/register",
        json=body | {"password": "weakpassword"},
    )

    assert weak_password.status_code == 422
    assert "weakpassword" not in weak_password.text
