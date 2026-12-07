from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.database.mongodb import database
from app.schemas.message_interactions import (
    ForwardRequest,
    ReactionRequest,
    ReplyRequest,
)
from app.services.message_service import create_message
from app.utils.dependencies import get_current_user

router = APIRouter(prefix="/messages", tags=["Message Interactions"])
messages_collection = database["messages"]
users_collection = database["users"]
starred_messages_collection = database["starred_messages"]
pinned_messages_collection = database["pinned_messages"]


async def get_participant_message(
    message_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    if not ObjectId.is_valid(message_id):
        return None

    return await messages_collection.find_one(
        {
            "_id": ObjectId(message_id),
            "$or": [
                {"sender_id": user_id},
                {"receiver_id": user_id},
            ],
            "is_deleted_for_everyone": {"$ne": True},
            "deleted_for": {"$ne": user_id},
        }
    )


@router.post("/{message_id}/reply", status_code=status.HTTP_201_CREATED)
async def reply_to_message(
    message_id: str,
    payload: ReplyRequest,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    original = await get_participant_message(message_id, user_id)
    if original is None:
        raise HTTPException(status_code=404, detail="Message not found")

    content = payload.content.strip()
    if not content:
        raise HTTPException(
            status_code=422,
            detail="Message content cannot be empty",
        )

    receiver_id = (
        original["receiver_id"]
        if original["sender_id"] == user_id
        else original["sender_id"]
    )
    message = await create_message(
        user_id,
        receiver_id,
        content,
        reply_to=str(original["_id"]),
    )
    return {
        "id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "content": message["content"],
        "reply_to": message["reply_to"],
        "created_at": message["created_at"],
    }


@router.post("/{message_id}/forward", status_code=status.HTTP_201_CREATED)
async def forward_message(
    message_id: str,
    payload: ForwardRequest,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    original = await get_participant_message(message_id, user_id)
    if original is None:
        raise HTTPException(status_code=404, detail="Message not found")

    if not ObjectId.is_valid(payload.receiver_id):
        raise HTTPException(status_code=400, detail="Invalid receiver ID")
    receiver = await users_collection.find_one({"_id": ObjectId(payload.receiver_id)})
    if receiver is None:
        raise HTTPException(status_code=404, detail="Receiver not found")

    message = await create_message(
        user_id,
        payload.receiver_id,
        original["content"],
        forwarded_from=str(original["_id"]),
    )
    return {
        "id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "content": message["content"],
        "forwarded_from": message["forwarded_from"],
        "created_at": message["created_at"],
    }


@router.post("/{message_id}/reaction")
async def add_reaction(
    message_id: str,
    payload: ReactionRequest,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    await messages_collection.update_one(
        {"_id": message["_id"]},
        {
            "$addToSet": {
                "reactions": {
                    "user_id": user_id,
                    "emoji": payload.emoji,
                }
            }
        },
    )
    return {"message": "Reaction added"}


@router.delete("/{message_id}/reaction")
async def remove_reaction(
    message_id: str,
    emoji: str = Query(min_length=1, max_length=16),
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    await messages_collection.update_one(
        {"_id": message["_id"]},
        {
            "$pull": {
                "reactions": {
                    "user_id": user_id,
                    "emoji": emoji,
                }
            }
        },
    )
    return {"message": "Reaction removed"}


@router.post("/{message_id}/star")
async def star_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    if await get_participant_message(message_id, user_id) is None:
        raise HTTPException(status_code=404, detail="Message not found")

    await starred_messages_collection.update_one(
        {
            "user_id": user_id,
            "message_id": message_id,
        },
        {
            "$setOnInsert": {
                "user_id": user_id,
                "message_id": message_id,
                "created_at": datetime.now(UTC),
            }
        },
        upsert=True,
    )
    return {"message": "Message starred"}


@router.delete("/{message_id}/star")
async def unstar_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    result = await starred_messages_collection.delete_one(
        {
            "user_id": user_id,
            "message_id": message_id,
        }
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Starred message not found")
    return {"message": "Message unstarred"}


@router.post("/{message_id}/pin")
async def pin_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    if await get_participant_message(message_id, user_id) is None:
        raise HTTPException(status_code=404, detail="Message not found")

    existing_pin = await pinned_messages_collection.find_one({"message_id": message_id})
    if existing_pin and existing_pin["pinned_by"] != user_id:
        raise HTTPException(status_code=409, detail="Message is already pinned")

    await pinned_messages_collection.update_one(
        {"message_id": message_id},
        {
            "$setOnInsert": {
                "message_id": message_id,
                "pinned_by": user_id,
                "created_at": datetime.now(UTC),
            }
        },
        upsert=True,
    )
    return {"message": "Message pinned"}


@router.delete("/{message_id}/pin")
async def unpin_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    result = await pinned_messages_collection.delete_one(
        {
            "message_id": message_id,
            "pinned_by": user_id,
        }
    )
    if result.deleted_count == 0:
        raise HTTPException(
            status_code=404,
            detail="Pinned message not found or you did not pin it",
        )
    return {"message": "Message unpinned"}


@router.get("/{message_id}/info")
async def message_info(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    return {
        "message_id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "created_at": message.get("created_at"),
        "edited": message.get("edited", False),
        "edited_at": message.get("edited_at"),
        "delivery_status": message.get("delivery_status", "sent"),
        "delivered_at": message.get("delivered_at"),
        "read_at": message.get("read_at"),
    }
