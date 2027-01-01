import re

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import database
from app.schemas.user import UserSettingsUpdate
from app.utils.dependencies import get_current_user
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/users", tags=["Users"])
users_collection = database["users"]
reports_collection = database["user_reports"]


class ProfileUpdate(BaseModel):
    username: str = Field(min_length=3, max_length=30)


class UserReport(BaseModel):
    user_id: str
    reason: str = Field(min_length=5, max_length=500)


@router.get("/me")
async def get_current_user_profile(current_user: dict = Depends(get_current_user)):
    """Return profile details and messaging preferences for the authenticated user."""
    return {
        "id": str(current_user["_id"]),
        "username": current_user["username"],
        "email": current_user["email"],
        "about": current_user.get("about", ""),
        "avatar_url": current_user.get("avatar_url"),
        "read_receipts_enabled": current_user.get("read_receipts_enabled", True),
        "notifications_enabled": current_user.get("notifications_enabled", False),
    }


@router.patch("/me/profile")
async def update_current_user_profile(
    payload: ProfileUpdate, current_user: dict = Depends(get_current_user)
):
    """Update the authenticated user's unique display username."""
    username = payload.username.strip()
    if len(username) < 3:
        raise HTTPException(
            status_code=422, detail="Username must be at least 3 characters"
        )
    duplicate = await users_collection.find_one(
        {"username": username, "_id": {"$ne": current_user["_id"]}}
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="Username is already taken")
    try:
        await users_collection.update_one(
            {"_id": current_user["_id"]}, {"$set": {"username": username}}
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=409, detail="Username is already taken"
        ) from None
    return {"id": str(current_user["_id"]), "username": username}


@router.post("/{user_id}/block")
async def block_user(user_id: str, current_user: dict = Depends(get_current_user)):
    """Block another user so they cannot message or call the authenticated user."""
    if not ObjectId.is_valid(user_id) or user_id == str(current_user["_id"]):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    await users_collection.update_one(
        {"_id": current_user["_id"]}, {"$addToSet": {"blocked_users": user_id}}
    )
    return {"blocked": True, "user_id": user_id}


@router.delete("/{user_id}/block")
async def unblock_user(user_id: str, current_user: dict = Depends(get_current_user)):
    """Remove a user from the authenticated user's block list."""
    await users_collection.update_one(
        {"_id": current_user["_id"]}, {"$pull": {"blocked_users": user_id}}
    )
    return {"blocked": False, "user_id": user_id}


@router.post("/report")
async def report_user(
    payload: UserReport, current_user: dict = Depends(get_current_user)
):
    """Submit an abuse or safety report against another user account."""
    if not ObjectId.is_valid(payload.user_id) or payload.user_id == str(
        current_user["_id"]
    ):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    if not await users_collection.find_one({"_id": ObjectId(payload.user_id)}):
        raise HTTPException(status_code=404, detail="User not found")
    reason = payload.reason.strip()
    if len(reason) < 5:
        raise HTTPException(
            status_code=422, detail="Reason must be at least 5 characters"
        )
    await reports_collection.insert_one(
        {
            "reporter_id": str(current_user["_id"]),
            "reported_user_id": payload.user_id,
            "reason": reason,
        }
    )
    return {"reported": True}


@router.patch("/me/settings")
async def update_current_user_settings(
    payload: UserSettingsUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update read receipt and notification preferences for the authenticated user."""
    settings = {}

    if payload.read_receipts_enabled is not None:
        settings["read_receipts_enabled"] = payload.read_receipts_enabled

    if payload.notifications_enabled is not None:
        settings["notifications_enabled"] = payload.notifications_enabled

    if not settings:
        raise HTTPException(
            status_code=400,
            detail="At least one setting must be provided",
        )

    await users_collection.update_one(
        {"_id": current_user["_id"]},
        {"$set": settings},
    )

    return {
        "id": str(current_user["_id"]),
        **settings,
    }


@router.get("/{user_id}/presence")
async def get_user_presence(
    user_id: str, current_user: dict = Depends(get_current_user)
):
    """Check whether the specified user currently has an active WebSocket connection."""
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    user = await users_collection.find_one({"_id": ObjectId(user_id)}, {"username": 1})
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user_id": user_id, "online": user_id in manager.active_connections}


@router.get("/me/blocked")
async def list_blocked_users(current_user: dict = Depends(get_current_user)):
    """List all users currently blocked by the authenticated user."""
    ids = [
        item
        for item in current_user.get("blocked_users", [])
        if ObjectId.is_valid(item)
    ]
    users = await users_collection.find(
        {"_id": {"$in": [ObjectId(item) for item in ids]}}, {"username": 1, "email": 1}
    ).to_list(length=100)
    return [
        {"id": str(user["_id"]), "username": user["username"], "email": user["email"]}
        for user in users
    ]


@router.get("")
async def list_directory_users(
    q: str | None = Query(default=None, max_length=50),
    current_user: dict = Depends(get_current_user),
):
    """List or search discoverable users, excluding self and blocked accounts."""
    excluded = [current_user["_id"]]
    excluded.extend(
        ObjectId(item)
        for item in current_user.get("blocked_users", [])
        if ObjectId.is_valid(item)
    )
    query: dict = {"_id": {"$nin": excluded}}
    if q and q.strip():
        escaped = re.escape(q.strip())
        query["$or"] = [
            {"username": {"$regex": escaped, "$options": "i"}},
            {"email": {"$regex": escaped, "$options": "i"}},
        ]

    users = (
        await users_collection.find(
            query,
            {"password": 0},  # nosec B105
        )
        .sort([("username", 1)])
        .limit(100)
        .to_list(length=100)
    )
    return [
        {
            "id": str(user["_id"]),
            "username": user["username"],
            "email": user["email"],
            "avatar_url": user.get("avatar_url"),
        }
        for user in users
    ]
