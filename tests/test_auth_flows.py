"""Sign up, login, sessions and recovery against a real MongoDB (skipped if none)."""

import uuid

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

EMAIL = "gowthami@example.com"
PASSWORD = "StrongPass@123"
NEW = "NewStrong@123"
ANSWERS = [
    {"question_id": 1, "answer": "Chinnu"},
    {"question_id": 2, "answer": "Little Flower School"},
    {"question_id": 3, "answer": "SV University"},
]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    probe = MongoClient(settings.MONGODB_URL, serverSelectionTimeoutMS=1000)
    try:
        probe.admin.command("ping")
    except PyMongoError:
        pytest.skip("MongoDB is not running")

    name = f"auth_test_{uuid.uuid4().hex[:8]}"
    client = AsyncMongoClient(settings.MONGODB_URL)
    database = client[name]
    monkeypatch.setattr(mongodb, "client", client)
    monkeypatch.setattr(mongodb, "database", database)
    monkeypatch.setattr(dependencies, "database", database)
    monkeypatch.setattr(auth, "users_collection", database["users"])

    async def no_pending(_):
        return None

    monkeypatch.setattr(chat, "mark_pending_delivered", no_pending)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    mails: list[str] = []
    monkeypatch.setattr(
        email_service, "deliver", lambda to, s, body: mails.append(body)
    )

    with TestClient(app_main.app) as api:
        yield api, mails, probe[name]
    probe.drop_database(name)
    probe.close()


def code(mails):
    return mails[-1].split("Your code is ")[1][:6]


def login(api, password=PASSWORD, who=EMAIL):
    return api.post(
        "/auth/login", json={"username_or_email": who, "password": password}
    )


def bearer(tokens):
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def new_user(api, mails):
    body = {"username": "gowthami", "email": EMAIL, "password": PASSWORD}
    assert api.post("/auth/register", json=body).status_code == 201
    assert login(api).status_code == 403
    verify = {"email": EMAIL, "otp": code(mails)}
    assert api.post("/auth/verify-email", json=verify).status_code == 200
    return login(api).json()


def setup_questions(api, tokens):
    response = api.post(
        "/security/setup", json={"answers": ANSWERS}, headers=bearer(tokens)
    )
    assert response.status_code == 200


def test_signup_login_refresh_logout(env):
    api, mails, db = env
    first = new_user(api, mails)
    assert first["security_setup_required"] is True
    assert db["users"].find_one()["password"].startswith("$2b$")
    assert login(api, who="gowthami").status_code == 200
    assert api.get("/auth/me", headers=bearer(first)).json()["email"] == EMAIL

    body = {"refresh_token": first["refresh_token"]}
    second = api.post("/auth/refresh", json=body).json()
    assert api.get("/users/me", headers=bearer(second)).status_code == 200
    assert api.post("/auth/refresh", json=body).status_code == 401  # reuse
    assert api.get("/users/me", headers=bearer(second)).status_code == 401

    third = login(api).json()
    with api.websocket_connect(f"/ws?token={third['access_token']}") as socket:
        assert api.post("/auth/logout", headers=bearer(third)).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert api.get("/auth/me", headers=bearer(third)).status_code == 401


def test_forgot_reset_and_change_password(env):
    api, mails, _ = env
    tokens = new_user(api, mails)
    setup_questions(api, tokens)
    again = api.post(
        "/security/setup", json={"answers": ANSWERS}, headers=bearer(tokens)
    )
    assert again.status_code == 400

    api.post("/auth/forgot-password", json={"email": EMAIL})
    otp = {"email": EMAIL, "otp": code(mails)}
    flow = api.post("/auth/verify-reset-otp", json=otp).json()
    assert api.post("/auth/verify-reset-otp", json=otp).status_code == 400

    def reset(token, password=NEW):
        body = {
            "recovery_token": token,
            "new_password": password,
            "confirm_password": password,
        }
        return api.post("/auth/reset-password", json=body).status_code

    assert reset(flow["flow_token"]) == 400  # cannot skip the answers
    answers = {"flow_token": flow["flow_token"], "answers": ANSWERS}
    wrong = [a | {"answer": "nope"} for a in ANSWERS]
    bad = answers | {"answers": wrong}
    assert api.post("/auth/verify-security-answers", json=bad).status_code == 400
    token = api.post("/auth/verify-security-answers", json=answers).json()
    assert reset(token["recovery_token"], PASSWORD) == 400
    assert reset(token["recovery_token"]) == 200
    assert reset(token["recovery_token"], "Other@12345") == 400
    assert api.get("/auth/me", headers=bearer(tokens)).status_code == 401

    fresh = login(api, NEW).json()
    change = {
        "current_password": NEW,
        "new_password": "Updated@12345",
        "confirm_password": "Updated@12345",
    }
    url = "/auth/change-password"
    assert api.post(url, json=change, headers=bearer(fresh)).status_code == 200
    assert api.get("/auth/me", headers=bearer(fresh)).status_code == 401
    assert login(api, "Updated@12345").status_code == 200


def test_old_accounts_still_work_and_codes_lock(env):
    api, mails, db = env
    # An account created before this feature has no is_verified field.
    from app.utils.security import hash_password

    db["users"].insert_one(
        {
            "username": "old",
            "email": "old@example.com",
            "password": hash_password("x" * 8),
        }
    )
    assert login(api, "x" * 8, "old@example.com").status_code == 200

    body = {"username": "gowthami", "email": EMAIL, "password": PASSWORD}
    api.post("/auth/register", json=body)
    otp = code(mails)
    wrong = f"{(int(otp) + 1) % 1000000:06d}"
    for _ in range(5):
        api.post("/auth/verify-email", json={"email": EMAIL, "otp": wrong})
    locked = api.post("/auth/verify-email", json={"email": EMAIL, "otp": otp})
    assert locked.status_code == 400

    weak = api.post("/auth/register", json=body | {"password": "weakpassword"})
    assert weak.status_code == 422 and "weakpassword" not in weak.text
