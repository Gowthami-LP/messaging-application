from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.database.mongodb import database
from app.routes.groups import broadcast_group, get_member_group
from app.schemas.message_interactions import (
    ForwardRequest,
    ReactionRequest,
    ReplyRequest,
)
from app.services.message_service import (
    active_expiry_filter,
    create_message,
    deliver_message_realtime,
    get_or_create_direct_conversation,
    resolve_disappearing_expiry,
    serialize_message_payload,
)
from app.utils.dependencies import get_current_user
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/messages", tags=["Message Interactions"])
messages_collection = database["messages"]
users_collection = database["users"]
conversations_collection = database["conversations"]
starred_messages_collection = database["starred_messages"]
pinned_messages_collection = database["pinned_messages"]


async def get_participant_message(
    message_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    if not ObjectId.is_valid(message_id):
        return None

    message = await messages_collection.find_one(
        {
            "_id": ObjectId(message_id),
            "is_deleted_for_everyone": {"$ne": True},
            "deleted_for": {"$ne": user_id},
            **active_expiry_filter(),
        }
    )
    if message is None:
        return None
    if message.get("group_id"):
        try:
            await get_member_group(message["group_id"], user_id)
        except HTTPException:
            return None
        return message
    conversation_id = message.get("conversation_id")
    if not conversation_id or message.get("conversation_type") != "direct":
        return None
    conversation = (
        await conversations_collection.find_one(
            {
                "_id": ObjectId(conversation_id),
                "participants": user_id,
                "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
            }
        )
        if ObjectId.is_valid(conversation_id)
        else None
    )
    return message if conversation else None


async def notify_message_participants(
    message: dict, event: dict, *, exclude_user: str | None = None
) -> None:
    if message.get("group_id"):
        await broadcast_group(message["group_id"], event, exclude_user=exclude_user)
        return
    other_id = _other_participant(message, exclude_user or message["sender_id"])
    await manager.send_personal_message(other_id, event)


def _other_participant(message: dict[str, Any], user_id: str) -> str:
    return (
        message["receiver_id"]
        if message["sender_id"] == user_id
        else message["sender_id"]
    )


@router.post("/{message_id}/reply", status_code=status.HTTP_201_CREATED)
async def reply_to_message(
    message_id: str,
    payload: ReplyRequest,
    current_user: dict = Depends(get_current_user),
):
    """Reply to an accessible direct or group message and deliver it in real time."""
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

    if original.get("group_id"):
        group_id = original["group_id"]
        group = await database["groups"].find_one_and_update(
            {"_id": ObjectId(group_id), "members": user_id},
            {"$inc": {"message_sequence": 1}},
            return_document=True,
        )
        if group is None:
            raise HTTPException(status_code=404, detail="Group not found")
        unread_by = [m for m in group.get("members", []) if m != user_id]
        delivery_by = {m: "sent" for m in unread_by}
        delivery_by[user_id] = "read"
        message = await create_message(
            user_id,
            group_id,
            content,
            reply_to=str(original["_id"]),
            group_id=group_id,
            message_sequence=group["message_sequence"],
            unread_by=unread_by,
        )
        await messages_collection.update_one(
            {"_id": message["_id"]},
            {"$set": {"delivery_by": delivery_by, "read_by": {}}},
        )
        message["delivery_by"] = delivery_by
        message["read_by"] = {}
        response = {
            "type": "group_message",
            **serialize_message_payload(message, current_user_id=user_id),
            "group_id": group_id,
            "sender_name": current_user["username"],
        }
        await broadcast_group(group_id, response)
        return {key: value for key, value in response.items() if key != "type"}

    receiver_id = _other_participant(original, user_id)
    expires_at = await resolve_disappearing_expiry(user_id, receiver_id)
    message = await create_message(
        user_id,
        receiver_id,
        content,
        reply_to=str(original["_id"]),
        expires_at=expires_at,
        conversation_id=str(
            (await get_or_create_direct_conversation(user_id, receiver_id))["_id"]
        ),
    )
    await deliver_message_realtime(message)
    return {
        "id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "content": message["content"],
        "message_type": message["message_type"],
        "delivery_status": message["delivery_status"],
        "reply_to": message["reply_to"],
        "expires_at": message.get("expires_at"),
        "created_at": message["created_at"],
    }


@router.post("/{message_id}/forward", status_code=status.HTTP_201_CREATED)
async def forward_message(
    message_id: str,
    payload: ForwardRequest,
    current_user: dict = Depends(get_current_user),
):
    """Forward an accessible message and its attachment to another unblocked user."""
    user_id = str(current_user["_id"])
    original = await get_participant_message(message_id, user_id)
    if original is None:
        raise HTTPException(status_code=404, detail="Message not found")

    if not ObjectId.is_valid(payload.receiver_id):
        raise HTTPException(status_code=400, detail="Invalid receiver ID")
    receiver = await users_collection.find_one({"_id": ObjectId(payload.receiver_id)})
    if receiver is None:
        raise HTTPException(status_code=404, detail="Receiver not found")
    if user_id in receiver.get("blocked_users", []):
        raise HTTPException(status_code=403, detail="You cannot message this user")
    sender = await users_collection.find_one(
        {"_id": ObjectId(user_id)}, {"blocked_users": 1}
    )
    if payload.receiver_id in (sender or {}).get("blocked_users", []):
        raise HTTPException(
            status_code=403, detail="Unblock this user before messaging"
        )

    expires_at = await resolve_disappearing_expiry(user_id, payload.receiver_id)
    message = await create_message(
        user_id,
        payload.receiver_id,
        original["content"],
        message_type=original.get("message_type", "text"),
        forwarded_from=str(original["_id"]),
        attachment=original.get("attachment"),
        expires_at=expires_at,
        conversation_id=str(
            (await get_or_create_direct_conversation(user_id, payload.receiver_id))[
                "_id"
            ]
        ),
    )
    await deliver_message_realtime(message)
    return {
        "id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "content": message["content"],
        "message_type": message["message_type"],
        "delivery_status": message["delivery_status"],
        "forwarded_from": message["forwarded_from"],
        "attachment": message.get("attachment"),
        "expires_at": message.get("expires_at"),
        "created_at": message["created_at"],
    }


@router.get("/{message_id}/copy")
async def copy_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Return copyable plain text (including attachment filename) for a message."""
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    attachment = message.get("attachment")
    copy_text = message["content"]
    if attachment and attachment.get("original_filename"):
        copy_text = f"{message['content']} ({attachment['original_filename']})"

    return {
        "message_id": str(message["_id"]),
        "message_type": message.get("message_type", "text"),
        "content": message["content"],
        "copy_text": copy_text,
    }


@router.post("/{message_id}/reaction")
async def add_reaction(
    message_id: str,
    payload: ReactionRequest,
    current_user: dict = Depends(get_current_user),
):
    """Add an emoji reaction to a message and notify other conversation participants."""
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
    updated = await messages_collection.find_one({"_id": message["_id"]})
    await notify_message_participants(
        message,
        {
            "type": "reaction_updated",
            "message_id": message_id,
            "reactions": updated.get("reactions", []) if updated else [],
        },
    )
    return {
        "message": "Reaction added",
        "reactions": updated.get("reactions", []) if updated else [],
    }


@router.delete("/{message_id}/reaction")
async def remove_reaction(
    message_id: str,
    emoji: str = Query(min_length=1, max_length=16),
    current_user: dict = Depends(get_current_user),
):
    """Remove the authenticated user's emoji reaction from a message."""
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
    updated = await messages_collection.find_one({"_id": message["_id"]})
    await notify_message_participants(
        message,
        {
            "type": "reaction_updated",
            "message_id": message_id,
            "reactions": updated.get("reactions", []) if updated else [],
        },
    )
    return {
        "message": "Reaction removed",
        "reactions": updated.get("reactions", []) if updated else [],
    }


@router.post("/{message_id}/star")
async def star_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Bookmark a message as starred for the authenticated user."""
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
    """Remove a message from the authenticated user's starred list."""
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
    """Pin an accessible message in the conversation and notify participants."""
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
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
    await notify_message_participants(
        message,
        {
            "type": "pin_updated",
            "message_id": message_id,
            "is_pinned": True,
        },
    )
    return {"message": "Message pinned"}


@router.delete("/{message_id}/pin")
async def unpin_message(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Unpin a message that was pinned by the authenticated user."""
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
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
    if message is not None:
        await notify_message_participants(
            message,
            {
                "type": "pin_updated",
                "message_id": message_id,
                "is_pinned": False,
            },
        )
    return {"message": "Message unpinned"}


@router.post("/{message_id}/unread")
async def mark_message_unread(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark a specific message (and its direct conversation) unread for the user."""
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    await messages_collection.update_one(
        {"_id": message["_id"]},
        {"$addToSet": {"unread_by": user_id}},
    )
    if not message.get("group_id"):
        participant_key = ":".join(
            sorted([message["sender_id"], message["receiver_id"]])
        )
        await conversations_collection.update_one(
            {"participant_key": participant_key, "participants": user_id},
            {"$set": {f"read_state.{user_id}.unread": True}},
        )
    return {"message": "Message marked as unread", "message_id": message_id}


@router.get("/{message_id}/info")
async def get_message_info(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Return delivery, read, edit, reaction, star, pin, and attachment metadata."""
    user_id = str(current_user["_id"])
    message = await get_participant_message(message_id, user_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    starred = await starred_messages_collection.find_one(
        {"user_id": user_id, "message_id": message_id}
    )
    pinned = await pinned_messages_collection.find_one({"message_id": message_id})

    return {
        "message_id": str(message["_id"]),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "message_type": message.get("message_type", "text"),
        "created_at": message.get("created_at"),
        "edited": message.get("edited", False),
        "edited_at": message.get("edited_at"),
        "delivery_status": message.get("delivery_status", "sent"),
        "delivered_at": message.get("delivered_at"),
        "read_at": message.get("read_at"),
        "reply_to": message.get("reply_to"),
        "forwarded_from": message.get("forwarded_from"),
        "reactions": message.get("reactions", []),
        "expires_at": message.get("expires_at"),
        "attachment": message.get("attachment"),
        "is_starred": starred is not None,
        "is_pinned": pinned is not None,
        "unread_by_me": user_id in message.get("unread_by", []),
    }
