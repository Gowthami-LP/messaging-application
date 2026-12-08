from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.config.settings import settings
from app.database.mongodb import database
from app.services.concurrency_service import concurrency_manager
from app.websocket.connection_manager import manager

messages_collection = database["messages"]
conversations_collection = database["conversations"]
users_collection = database["users"]


def active_expiry_filter(now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    return {
        "$or": [
            {"expires_at": None},
            {"expires_at": {"$exists": False}},
            {"expires_at": {"$gt": current}},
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
) -> dict[str, Any]:
    now = datetime.now(UTC)
    message: dict[str, Any] = {
        "sender_id": sender_id,
        "receiver_id": receiver_id,
        "content": content,
        "message_type": message_type,
        "edited": False,
        "edited_at": None,
        "deleted_for": [],
        "is_deleted_for_everyone": False,
        "reply_to": reply_to,
        "forwarded_from": forwarded_from,
        "reactions": [],
        "unread_by": [],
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
        return value.isoformat() if isinstance(value, datetime) else value

    return {
        "id": msg_id,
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
        payload["delivered_at"] = delivered_at.isoformat()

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
) -> dict[str, Any]:
    """Mark one message or all incoming messages from a user as read."""
    now = datetime.now(UTC)
    query: dict[str, Any] = {
        "receiver_id": reader_id,
        "is_deleted_for_everyone": {"$ne": True},
        "deleted_for": {"$ne": reader_id},
        "$or": [
            {"delivery_status": {"$ne": "read"}},
            {"unread_by": reader_id},
        ],
    }
    if message_id is not None:
        if not ObjectId.is_valid(message_id):
            return {"updated": 0, "message_ids": []}
        query["_id"] = ObjectId(message_id)
    elif other_user_id is not None:
        query["sender_id"] = other_user_id

    targets = await messages_collection.find(query).to_list(length=500)
    if not targets:
        if other_user_id:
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

    update_ops: dict[str, Any] = {"$pull": {"unread_by": reader_id}}
    if update_set:
        update_ops["$set"] = update_set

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
