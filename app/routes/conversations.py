from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import database
from app.schemas.conversation import (
    ConversationCreate,
    ConversationResponse,
    DisappearingSettingsRequest,
)
from app.services.message_service import active_expiry_filter, mark_messages_read
from app.utils.dependencies import get_current_user
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/conversations", tags=["Conversations"])
conversations_collection = database["conversations"]
users_collection = database["users"]
messages_collection = database["messages"]


@router.get("")
async def list_conversations(current_user: dict = Depends(get_current_user)):
    """List direct conversations for the authenticated user with last message and unread count."""
    user_id = str(current_user["_id"])
    conversations = (
        await conversations_collection.find({"participants": user_id})
        .sort([("created_at", -1)])
        .to_list(length=100)
    )

    results = []
    for conv in conversations:
        other_id = next(
            (pid for pid in conv.get("participants", []) if pid != user_id),
            None,
        )
        other_user = None
        if other_id and ObjectId.is_valid(other_id):
            user_doc = await users_collection.find_one(
                {"_id": ObjectId(other_id)},
                {"password": 0},  # nosec B105
            )
            if user_doc:
                other_user = {
                    "id": str(user_doc["_id"]),
                    "username": user_doc["username"],
                    "email": user_doc["email"],
                }

        last_message = None
        unread_count = 0
        if other_id:
            base_filter = {
                "conversation_id": str(conv["_id"]),
                "conversation_type": "direct",
                "group_id": {"$exists": False},
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
            latest = (
                await messages_collection.find(base_filter)
                .sort([("created_at", -1), ("_id", -1)])
                .limit(1)
                .to_list(length=1)
            )
            if latest:
                msg = latest[0]
                last_message = {
                    "id": str(msg["_id"]),
                    "content": msg["content"],
                    "message_type": msg.get("message_type", "text"),
                    "sender_id": msg["sender_id"],
                    "delivery_status": msg.get("delivery_status", "sent"),
                    "created_at": msg["created_at"],
                }

            unread_count = await messages_collection.count_documents(
                {
                    "conversation_id": str(conv["_id"]),
                    "conversation_type": "direct",
                    "group_id": {"$exists": False},
                    "sender_id": other_id,
                    "receiver_id": user_id,
                    "unread_by": user_id,
                    "deleted_for": {"$ne": user_id},
                    "is_deleted_for_everyone": {"$ne": True},
                    **active_expiry_filter(),
                }
            )

        read_state = conv.get("read_state", {}).get(user_id, {})
        results.append(
            {
                "conversation_id": str(conv["_id"]),
                "participants": conv["participants"],
                "other_user": other_user,
                "unread": bool(read_state.get("unread", False)) or unread_count > 0,
                "unread_count": unread_count,
                "disappearing_seconds": conv.get("disappearing_seconds"),
                "last_message": last_message,
                "created_at": conv["created_at"],
            }
        )
    return results


@router.post(
    "",
    response_model=ConversationResponse,
)
async def create_conversation(
    payload: ConversationCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a direct conversation with another user, or return the existing one."""
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(payload.other_user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    if payload.other_user_id == user_id:
        raise HTTPException(
            status_code=400,
            detail="You cannot create a conversation with yourself",
        )

    other_user = await users_collection.find_one(
        {"_id": ObjectId(payload.other_user_id)}
    )
    if other_user is None:
        raise HTTPException(status_code=404, detail="User not found")

    participants = sorted([user_id, payload.other_user_id])
    participant_key = ":".join(participants)
    conversation = await conversations_collection.find_one(
        {
            "$or": [
                {"participant_key": participant_key},
                {
                    "participants": {
                        "$all": participants,
                        "$size": 2,
                    }
                },
            ]
        }
    )
    if conversation is not None:
        return _conversation_response(conversation, created=False)

    now = datetime.now(UTC)
    document = {
        "type": "direct",
        "created_by": user_id,
        "updated_at": now,
        "participants": participants,
        "participant_key": participant_key,
        "disappearing_seconds": None,
        "read_state": {
            participant_id: {
                "unread": False,
                "last_read_at": now,
            }
            for participant_id in participants
        },
        "created_at": now,
    }
    try:
        result = await conversations_collection.insert_one(document)
    except DuplicateKeyError:
        conversation = await conversations_collection.find_one(
            {"participant_key": participant_key}
        )
        if conversation is None:
            raise
        return _conversation_response(conversation, created=False)

    document["_id"] = result.inserted_id
    return _conversation_response(document, created=True)


def _conversation_response(
    conversation: dict,
    *,
    created: bool,
) -> ConversationResponse:
    return ConversationResponse(
        conversation_id=str(conversation["_id"]),
        participants=conversation["participants"],
        created_at=conversation["created_at"],
        created=created,
        disappearing_seconds=conversation.get("disappearing_seconds"),
    )


@router.post("/{conversation_id}/unread")
async def mark_unread(
    conversation_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark a conversation as unread only for the authenticated participant."""
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID")

    result = await conversations_collection.update_one(
        {
            "_id": ObjectId(conversation_id),
            "participants": user_id,
        },
        {
            "$set": {
                f"read_state.{user_id}.unread": True,
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"message": "Conversation marked as unread"}


@router.post("/{conversation_id}/read")
async def mark_conversation_read(
    conversation_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark all incoming direct messages in a conversation as read."""
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID")

    conversation = await conversations_collection.find_one(
        {"_id": ObjectId(conversation_id), "participants": user_id}
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    summary = await mark_messages_read(user_id, conversation_id=conversation_id)
    return {"message": "Conversation marked as read", **summary}


@router.put("/{conversation_id}/disappearing")
async def update_disappearing_settings(
    conversation_id: str,
    payload: DisappearingSettingsRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set or disable disappearing-message expiration for a direct conversation."""
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID")

    seconds = (
        payload.disappearing_seconds
        if payload.disappearing_seconds and payload.disappearing_seconds > 0
        else None
    )
    conversation = await conversations_collection.find_one(
        {"_id": ObjectId(conversation_id), "participants": user_id}
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await conversations_collection.update_one(
        {"_id": ObjectId(conversation_id)},
        {"$set": {"disappearing_seconds": seconds}},
    )

    other_id = next(
        (pid for pid in conversation.get("participants", []) if pid != user_id),
        None,
    )
    if other_id:
        await manager.send_personal_message(
            other_id,
            {
                "type": "disappearing_updated",
                "conversation_id": conversation_id,
                "disappearing_seconds": seconds,
                "updated_by": user_id,
            },
        )

    return {
        "conversation_id": conversation_id,
        "disappearing_seconds": seconds,
    }
