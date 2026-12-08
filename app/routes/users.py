import re

from fastapi import APIRouter, Depends, Query

from app.database.mongodb import database
from app.schemas.user import UserSettingsUpdate
from app.utils.dependencies import get_current_user

router = APIRouter(prefix="/users", tags=["Users"])
users_collection = database["users"]


@router.get("/me")
async def get_profile(current_user: dict = Depends(get_current_user)):
    return {
        "id": str(current_user["_id"]),
        "username": current_user["username"],
        "email": current_user["email"],
        "read_receipts_enabled": current_user.get("read_receipts_enabled", True),
    }


@router.patch("/me/settings")
async def update_profile_settings(
    payload: UserSettingsUpdate,
    current_user: dict = Depends(get_current_user),
):
    await users_collection.update_one(
        {"_id": current_user["_id"]},
        {"$set": {"read_receipts_enabled": payload.read_receipts_enabled}},
    )
    return {
        "id": str(current_user["_id"]),
        "read_receipts_enabled": payload.read_receipts_enabled,
    }


@router.get("")
async def list_users(
    q: str | None = Query(default=None, max_length=50),
    current_user: dict = Depends(get_current_user),
):
    query: dict = {"_id": {"$ne": current_user["_id"]}}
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
        }
        for user in users
    ]
