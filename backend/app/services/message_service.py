from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.config.settings import settings
from app.database.mongodb import database
from app.services.concurrency_service import concurrency_manager
from app.websocket.connection_manager import manager

messages_collection = database["messages"]
conversations_collection = database["conversations"]
groups_collection = database["groups"]
users_collection = database["users"]


async def get_or_create_direct_conversation(user_a: str, user_b: str) -> dict[str, Any]:
    participants = sorted([user_a, user_b])
    participant_key = ":".join(participants)
    existing = await conversations_collection.find_one(
        {"participant_key": participant_key}
    )
    if existing:
        return existing
    now = datetime.now(UTC)
    document = {
        "type": "direct",
        "participants": participants,
        "participant_key": participant_key,
        "created_by": user_a,
        "created_at": now,
        "updated_at": now,
        "read_state": {
            uid: {"unread": False, "last_read_at": now} for uid in participants
        },
    }
    try:
        result = await conversations_collection.insert_one(document)
        document["_id"] = result.inserted_id
        return document
    except DuplicateKeyError:
        existing = await conversations_collection.find_one(
            {"participant_key": participant_key}
        )
        if existing is None:
            raise
        return existing


def active_expiry_filter(now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    return {
        "$and": [
            {
                "$or": [
                    {"expires_at": None},
                    {"expires_at": {"$exists": False}},
                    {"expires_at": {"$gt": current}},
                ]
            }
        ]
    }


def _participant_key(user_a: str, user_b: str) -> str:
    return ":".join(sorted([user_a, user_b]))


async def resolve_disappearing_expiry(
    sender_id: str,
    receiver_id: str,
    explicit_seconds: int | None = None,
) -> datetime | None:
    if explicit_seconds is not None and explicit_seconds > 0:
        return datetime.now(UTC) + timedelta(seconds=explicit_seconds)

    conversation = await conversations_collection.find_one(
        {"participant_key": _participant_key(sender_id, receiver_id)}
    )
    if conversation:
        seconds = conversation.get("disappearing_seconds")
        if isinstance(seconds, int) and seconds > 0:
            return datetime.now(UTC) + timedelta(seconds=seconds)
    return None


async def create_message(
    sender_id: str,
    receiver_id: str,
    content: str,
    *,
    message_type: str = "text",
    reply_to: str | None = None,
    forwarded_from: str | None = None,
    attachment: dict[str, Any] | None = None,
    expires_at: datetime | None = None,
    conversation_id: str | None = None,
    group_id: str | None = None,
    message_sequence: int | None = None,
    unread_by: list[str] | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    if unread_by is None:
        unread_by = [receiver_id] if not group_id and receiver_id != sender_id else []
    message: dict[str, Any] = {
        "sender_id": sender_id,
        "receiver_id": receiver_id,
        # Keep receiver_id for older clients, but make conversation identity
        # explicit so group messages can never satisfy a direct-chat query.
        "conversation_id": conversation_id or group_id,
        "conversation_type": "group" if group_id else "direct",
        **({"group_id": group_id} if group_id else {}),
        **(
            {"message_sequence": message_sequence}
            if message_sequence is not None
            else {}
        ),
        "content": content,
        "message_type": message_type,
        "edited": False,
        "edited_at": None,
        "deleted_for": [],
        "is_deleted_for_everyone": False,
        "reply_to": reply_to,
        "forwarded_from": forwarded_from,
        "reactions": [],
        "unread_by": list(dict.fromkeys(unread_by)),
        "delivery_status": "sent",
        "delivered_at": None,
        "read_at": None,
        "expires_at": expires_at,
        "attachment": attachment,
        "created_at": now,
    }
    result = await messages_collection.insert_one(message)
    message["_id"] = result.inserted_id
    concurrency_manager.log_event(
        "message_created",
        {
            "message_id": str(result.inserted_id),
            "message_type": message_type,
            "has_expiry": expires_at is not None,
        },
    )
    return message


def serialize_message_payload(
    message: dict[str, Any],
    *,
    current_user_id: str | None = None,
    starred_ids: set[str] | None = None,
    pinned_ids: set[str] | None = None,
) -> dict[str, Any]:
    msg_id = str(message["_id"])
    created_at = message["created_at"]
    edited_at = message.get("edited_at")
    delivered_at = message.get("delivered_at")
    read_at = message.get("read_at")
    expires_at = message.get("expires_at")

    def _iso(value: Any) -> Any:
        if not isinstance(value, datetime):
            return value
        # BSON dates are UTC; older Mongo clients may decode them as naive.
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    return {
        "id": msg_id,
        "conversation_id": message.get("conversation_id"),
        "conversation_type": message.get(
            "conversation_type", "group" if message.get("group_id") else "direct"
        ),
        "group_id": message.get("group_id"),
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "content": message["content"],
        "edited": message.get("edited", False),
        "message_type": message.get("message_type", "text"),
        "delivery_status": message.get(
            "delivery_status",
            message.get("status", "sent"),
        ),
        "created_at": _iso(created_at),
        "edited_at": _iso(edited_at),
        "delivered_at": _iso(delivered_at),
        "read_at": _iso(read_at),
        "reply_to": message.get("reply_to"),
        "forwarded_from": message.get("forwarded_from"),
        "reactions": message.get("reactions", []),
        "expires_at": _iso(expires_at),
        "attachment": message.get("attachment"),
        "is_starred": msg_id in starred_ids if starred_ids is not None else False,
        "is_pinned": msg_id in pinned_ids if pinned_ids is not None else False,
        "unread_by_me": (
            current_user_id in message.get("unread_by", [])
            if current_user_id is not None
            else False
        ),
        "delivery_by": message.get("delivery_by", {}),
        "read_by": message.get("read_by", {}),
    }


async def deliver_message_realtime(message: dict[str, Any]) -> dict[str, Any]:
    """Push a new message over WebSocket and update delivery status if online."""
    receiver_id = message["receiver_id"]
    sender_id = message["sender_id"]
    payload = serialize_message_payload(message)

    delivered = await manager.send_personal_message(
        receiver_id,
        {"type": "new_message", **payload},
    )
    if delivered:
        delivered_at = datetime.now(UTC)
        await messages_collection.update_one(
            {"_id": message["_id"]},
            {
                "$set": {
                    "delivery_status": "delivered",
                    "delivered_at": delivered_at,
                }
            },
        )
        message["delivery_status"] = "delivered"
        message["delivered_at"] = delivered_at
        payload["delivery_status"] = "delivered"
        payload["delivered_at"] = delivered_at.isoformat().replace("+00:00", "Z")

    await manager.send_personal_message(
        sender_id,
        {"type": "message_sent", **payload},
    )
    return message


async def mark_pending_delivered(user_id: str) -> int:
    """When a user connects, mark all 'sent' messages addressed to them as 'delivered'."""
    now = datetime.now(UTC)
    pending = await messages_collection.find(
        {
            "receiver_id": user_id,
            "conversation_type": "direct",
            "group_id": {"$exists": False},
            "delivery_status": "sent",
            "is_deleted_for_everyone": {"$ne": True},
        }
    ).to_list(length=500)

    if not pending:
        return 0

    message_ids = [msg["_id"] for msg in pending]
    await messages_collection.update_many(
        {"_id": {"$in": message_ids}},
        {"$set": {"delivery_status": "delivered", "delivered_at": now}},
    )

    by_sender: dict[str, list[str]] = {}
    for msg in pending:
        by_sender.setdefault(msg["sender_id"], []).append(str(msg["_id"]))

    for sender_id, ids in by_sender.items():
        await manager.send_personal_message(
            sender_id,
            {
                "type": "status_update",
                "delivery_status": "delivered",
                "delivered_at": now.isoformat(),
                "message_ids": ids,
                "receiver_id": user_id,
            },
        )
    return len(message_ids)


async def mark_messages_read(
    reader_id: str,
    *,
    other_user_id: str | None = None,
    message_id: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Mark one message or all incoming messages from a user as read."""
    now = datetime.now(UTC)
    query: dict[str, Any] = {
        "receiver_id": reader_id,
        "is_deleted_for_everyone": {"$ne": True},
        "deleted_for": {"$ne": reader_id},
        "unread_by": reader_id,
    }
    if message_id is not None:
        if not ObjectId.is_valid(message_id):
            return {"updated": 0, "message_ids": []}
        query["_id"] = ObjectId(message_id)
    elif conversation_id is not None:
        query["conversation_id"] = conversation_id
        query["group_id"] = {"$exists": False}
    elif other_user_id is not None:
        query["sender_id"] = other_user_id
        query["group_id"] = {"$exists": False}

    targets = await messages_collection.find(query).to_list(length=500)
    if not targets:
        if conversation_id is not None and ObjectId.is_valid(conversation_id):
            await conversations_collection.update_one(
                {"_id": ObjectId(conversation_id), "participants": reader_id},
                {
                    "$set": {
                        f"read_state.{reader_id}.unread": False,
                        f"read_state.{reader_id}.last_read_at": now,
                    }
                },
            )
        elif other_user_id:
            await conversations_collection.update_one(
                {"participant_key": _participant_key(reader_id, other_user_id)},
                {
                    "$set": {
                        f"read_state.{reader_id}.unread": False,
                        f"read_state.{reader_id}.last_read_at": now,
                    }
                },
            )
        return {"updated": 0, "message_ids": []}

    reader_doc = await users_collection.find_one({"_id": ObjectId(reader_id)})
    receipts_enabled = (
        reader_doc.get("read_receipts_enabled", True) if reader_doc else True
    )

    target_ids = [msg["_id"] for msg in targets]
    update_set: dict[str, Any] = {}
    if receipts_enabled:
        update_set["delivery_status"] = "read"
        update_set["read_at"] = now

    update_set[f"read_by.{reader_id}"] = now
    update_ops: dict[str, Any] = {"$pull": {"unread_by": reader_id}, "$set": update_set}

    await messages_collection.update_many({"_id": {"$in": target_ids}}, update_ops)

    senders_to_notify: dict[str, list[str]] = {}
    for msg in targets:
        senders_to_notify.setdefault(msg["sender_id"], []).append(str(msg["_id"]))

    for sender_id, message_ids in senders_to_notify.items():
        await conversations_collection.update_one(
            {"participant_key": _participant_key(reader_id, sender_id)},
            {
                "$set": {
                    f"read_state.{reader_id}.unread": False,
                    f"read_state.{reader_id}.last_read_at": now,
                }
            },
        )
        if receipts_enabled:
            await manager.send_personal_message(
                sender_id,
                {
                    "type": "messages_read",
                    "reader_id": reader_id,
                    "read_at": now.isoformat(),
                    "message_ids": message_ids,
                },
            )

    return {
        "updated": len(target_ids),
        "message_ids": [str(mid) for mid in target_ids],
        "read_receipts_enabled": receipts_enabled,
    }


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
            **active_expiry_filter(),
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

    message = await messages_collection.find_one(
        {"_id": ObjectId(message_id), "is_deleted_for_everyone": {"$ne": True}}
    )
    if message is None:
        return False
    participant = user_id in {message.get("sender_id"), message.get("receiver_id")}
    if message.get("group_id"):
        participant = (
            await groups_collection.find_one(
                {"_id": ObjectId(message["group_id"]), "members": user_id}
            )
            is not None
        )
    if not participant:
        return False
    result = await messages_collection.update_one(
        {"_id": ObjectId(message_id), "is_deleted_for_everyone": {"$ne": True}},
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


async def purge_expired_messages() -> int:
    """Remove expired disappearing messages from DB and delete their uploaded files."""
    now = datetime.now(UTC)
    expired_docs = await messages_collection.find(
        {"expires_at": {"$ne": None, "$lte": now}}
    ).to_list(length=500)

    if not expired_docs:
        return 0

    expired_ids = [doc["_id"] for doc in expired_docs]
    expired_str_ids = [str(doc["_id"]) for doc in expired_docs]

    upload_dir = Path(settings.UPLOAD_DIR)
    file_paths: list[Path] = []
    for doc in expired_docs:
        attachment = doc.get("attachment")
        if isinstance(attachment, dict) and attachment.get("stored_filename"):
            file_paths.append(upload_dir / attachment["stored_filename"])

    await messages_collection.delete_many({"_id": {"$in": expired_ids}})
    await database["starred_messages"].delete_many(
        {"message_id": {"$in": expired_str_ids}}
    )
    await database["pinned_messages"].delete_many(
        {"message_id": {"$in": expired_str_ids}}
    )

    if file_paths:
        await concurrency_manager.delete_files_threaded(file_paths)

    concurrency_manager.log_event(
        "disappearing_purged",
        {"purged_count": len(expired_ids), "files_removed": len(file_paths)},
    )
    return len(expired_ids)
