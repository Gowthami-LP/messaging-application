"""Login sessions. One document per login; the refresh token rotates inside it."""

from datetime import UTC, datetime, timedelta

from bson import ObjectId

from app.config.settings import settings
from app.database import mongodb
from app.utils.auth_helpers import generate_token, hash_token
from app.utils.security import create_access_token
from app.websocket.connection_manager import manager


def _tokens(user_id: str, session_id: ObjectId, refresh_token: str) -> dict:
    return {
        "access_token": create_access_token(user_id, str(session_id)),
        "refresh_token": refresh_token,
        "token_type": "bearer",  # nosec B105
        "expires_in": settings.JWT_EXPIRE_MINUTES * 60,
    }


async def create_session(user_id: str) -> dict:
    refresh_token = generate_token()
    now = datetime.now(UTC)
    result = await mongodb.database["sessions"].insert_one(
        {
            "user_id": user_id,
            "token_hash": hash_token(refresh_token),
            "used_hashes": [],
            "revoked_at": None,
            "created_at": now,
            "expires_at": now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        }
    )
    return _tokens(user_id, result.inserted_id, refresh_token)


async def is_active(session_id: str, user_id: str) -> bool:
    session = await mongodb.database["sessions"].find_one(
        {
            "_id": ObjectId(session_id),
            "user_id": user_id,
            "revoked_at": None,
            "expires_at": {"$gt": datetime.now(UTC)},
        }
    )
    return session is not None


async def rotate(refresh_token: str) -> dict | None:
    sessions = mongodb.database["sessions"]
    old_hash = hash_token(refresh_token)
    new_token = generate_token()
    now = datetime.now(UTC)
    session = await sessions.find_one_and_update(
        {"token_hash": old_hash, "revoked_at": None, "expires_at": {"$gt": now}},
        {
            "$set": {
                "token_hash": hash_token(new_token),
                "expires_at": now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
            },
            "$push": {"used_hashes": old_hash},
        },
    )
    if session:
        return _tokens(session["user_id"], session["_id"], new_token)

    # An already used token came back: assume it was stolen and end that login.
    reused = await sessions.find_one({"used_hashes": old_hash})
    if reused:
        await revoke(reused["user_id"], str(reused["_id"]))
    return None


async def revoke(user_id: str, session_id: str | None = None) -> None:
    """Revoke one session, or all of the user's sessions, and close the chat socket."""
    query: dict = {"user_id": user_id, "revoked_at": None}
    if session_id:
        query["_id"] = ObjectId(session_id)
    await mongodb.database["sessions"].update_many(
        query, {"$set": {"revoked_at": datetime.now(UTC)}}
    )
    await manager.close(user_id, session_id)
