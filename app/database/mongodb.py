from bson import ObjectId
from pymongo import AsyncMongoClient

from app.config.settings import settings

client = AsyncMongoClient(settings.MONGODB_URL, tz_aware=True)
database = client[settings.DATABASE_NAME]


async def connect_database():
    await client.admin.command("ping")
    users_collection = database["users"]
    await users_collection.create_index("email", unique=True)
    await users_collection.create_index("username", unique=True)
    messages_collection = database["messages"]
    await messages_collection.create_index(
        [("sender_id", 1), ("receiver_id", 1), ("created_at", -1)]
    )
    await messages_collection.create_index(
        [("receiver_id", 1), ("sender_id", 1), ("created_at", -1)]
    )
    await messages_collection.create_index("expires_at")
    await messages_collection.create_index([("receiver_id", 1), ("delivery_status", 1)])
    await messages_collection.create_index("attachment.stored_filename")
    await messages_collection.create_index(
        [("conversation_id", 1), ("created_at", -1), ("_id", -1)]
    )
    await messages_collection.create_index(
        [("group_id", 1), ("created_at", -1), ("_id", -1)]
    )
    await messages_collection.create_index([("group_id", 1), ("unread_by", 1)])
    await database["starred_messages"].create_index(
        [("user_id", 1), ("message_id", 1)],
        unique=True,
    )
    await database["pinned_messages"].create_index(
        "message_id",
        unique=True,
    )
    await database["conversations"].create_index(
        "participant_key",
        unique=True,
        partialFilterExpression={"participant_key": {"$type": "string"}},
    )
    await database["conversations"].create_index(
        [("participants", 1), ("updated_at", -1)]
    )
    await database["groups"].create_index([("members", 1), ("created_at", -1)])
    await migrate_message_conversations()
    print("MongoDB connected successfully")


async def migrate_message_conversations() -> int:
    """Backfill conversation identity and per-user unread state without deleting data."""
    from app.services.message_service import get_or_create_direct_conversation

    messages = database["messages"]
    direct_conversations: dict[str, str] = {}
    migrated = 0
    async for message in messages.find(
        {
            "$or": [
                {"conversation_id": {"$exists": False}},
                {"conversation_type": {"$exists": False}},
                {"unread_by": {"$exists": False}},
            ]
        }
    ):
        group_id = message.get("group_id")
        if group_id:
            fields = {
                "conversation_id": str(message.get("conversation_id") or group_id),
                "conversation_type": "group",
            }
            if "unread_by" not in message:
                group = (
                    await database["groups"].find_one({"_id": ObjectId(group_id)})
                    if ObjectId.is_valid(group_id)
                    else None
                )
                members = group.get("members", []) if group else []
                joined_at = group.get("joined_at", {}) if group else {}
                joined_after_seq = group.get("joined_after_seq", {}) if group else {}
                sequence = message.get("message_sequence")
                fields["unread_by"] = [
                    uid
                    for uid in members
                    if uid != message.get("sender_id")
                    and (
                        (
                            sequence is not None
                            and sequence > joined_after_seq.get(uid, 0)
                        )
                        or (
                            sequence is None
                            and (
                                joined_at.get(uid) is None
                                or message.get("created_at") is None
                                or message["created_at"] >= joined_at[uid]
                            )
                        )
                    )
                    and message.get("delivery_status") != "read"
                ]
            await messages.update_one(
                {"_id": message["_id"]},
                {"$set": fields},
            )
            migrated += 1
            continue

        sender_id = message.get("sender_id")
        receiver_id = message.get("receiver_id")
        if not sender_id or not receiver_id or sender_id == receiver_id:
            continue
        key = ":".join(sorted([sender_id, receiver_id]))
        conversation_id = message.get("conversation_id")
        if not conversation_id:
            conversation_id = direct_conversations.get(key)
            if conversation_id is None:
                conversation = await get_or_create_direct_conversation(
                    sender_id, receiver_id
                )
                conversation_id = str(conversation["_id"])
                direct_conversations[key] = conversation_id
        fields = {"conversation_id": conversation_id, "conversation_type": "direct"}
        if "unread_by" not in message:
            conversation = (
                await database["conversations"].find_one(
                    {"_id": ObjectId(conversation_id)}
                )
                if ObjectId.is_valid(conversation_id)
                else None
            )
            read_at = (
                (conversation or {})
                .get("read_state", {})
                .get(receiver_id, {})
                .get("last_read_at")
            )
            created_at = message.get("created_at")
            already_read = message.get("delivery_status") == "read" or (
                read_at and created_at and read_at >= created_at
            )
            fields["unread_by"] = [] if already_read else [receiver_id]
        await messages.update_one({"_id": message["_id"]}, {"$set": fields})
        migrated += 1
    return migrated


async def close_database():
    await client.close()
    print("MongoDB connection closed")
