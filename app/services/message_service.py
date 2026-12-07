from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.database.mongodb import database

messages_collection = database["messages"]


async def create_message(
    sender_id: str,
    receiver_id: str,
    content: str,
    *,
    reply_to: str | None = None,
    forwarded_from: str | None = None,
) -> dict[str, Any]:
    message = {
        "sender_id": sender_id,
        "receiver_id": receiver_id,
        "content": content,
        "message_type": "text",
        "edited": False,
        "edited_at": None,
        "deleted_for": [],
        "is_deleted_for_everyone": False,
        "reply_to": reply_to,
        "forwarded_from": forwarded_from,
        "reactions": [],
        "delivery_status": "sent",
        "delivered_at": None,
        "read_at": None,
        "expires_at": None,
        "created_at": datetime.now(UTC),
    }
    result = await messages_collection.insert_one(message)
    message["_id"] = result.inserted_id
    return message


async def edit_message(
    message_id: str,
    sender_id: str,
    new_content: str,
) -> dict[str, Any] | None:
    if not ObjectId.is_valid(message_id):
        return None

    return await messages_collection.find_one_and_update(
        {
            "_id": ObjectId(message_id),
            "sender_id": sender_id,
            "deleted_for": {"$ne": sender_id},
            "is_deleted_for_everyone": {"$ne": True},
        },
        {
            "$set": {
                "content": new_content,
                "edited": True,
                "edited_at": datetime.now(UTC),
            }
        },
        return_document=ReturnDocument.AFTER,
    )


async def delete_message_for_me(
    message_id: str,
    user_id: str,
) -> bool:
    if not ObjectId.is_valid(message_id):
        return False

    result = await messages_collection.update_one(
        {
            "_id": ObjectId(message_id),
            "$or": [
                {"sender_id": user_id},
                {"receiver_id": user_id},
            ],
            "is_deleted_for_everyone": {"$ne": True},
        },
        {"$addToSet": {"deleted_for": user_id}},
    )
    return result.matched_count > 0


async def delete_message_for_everyone(
    message_id: str,
    sender_id: str,
) -> bool:
    if not ObjectId.is_valid(message_id):
        return False

    result = await messages_collection.update_one(
        {
            "_id": ObjectId(message_id),
            "sender_id": sender_id,
            "is_deleted_for_everyone": {"$ne": True},
        },
        {
            "$set": {
                "is_deleted_for_everyone": True,
                "deleted_at": datetime.now(UTC),
            }
        },
    )
    return result.matched_count > 0
