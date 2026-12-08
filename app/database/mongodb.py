from pymongo import AsyncMongoClient

from app.config.settings import settings

client = AsyncMongoClient(settings.MONGODB_URL)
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
    print("MongoDB connected successfully")


async def close_database():
    await client.close()
    print("MongoDB connection closed")
