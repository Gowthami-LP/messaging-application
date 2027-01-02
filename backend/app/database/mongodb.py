from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from app.config.settings import settings
from app.utils.logging_config import get_logger

logger = get_logger("database")

client = AsyncMongoClient(settings.MONGODB_URL)
database = client[settings.DATABASE_NAME]


async def connect_database():
    try:
        await client.admin.command("ping")

        users_collection = database["users"]
        await users_collection.create_index("email", unique=True)
        await users_collection.create_index("username", unique=True)

        sessions_collection = database["sessions"]
        await sessions_collection.create_index("token_hash", unique=True)
        await sessions_collection.create_index("used_hashes")
        await sessions_collection.create_index("user_id")
        await sessions_collection.create_index(
            "expires_at",
            expireAfterSeconds=0,
        )

        passkeys = database["passkeys"]
        await passkeys.create_index("credential_id", unique=True)
        await passkeys.create_index("user_id")

        passkey_challenges = database["passkey_challenges"]
        await passkey_challenges.create_index("challenge", unique=True)
        await passkey_challenges.create_index("expires_at", expireAfterSeconds=0)

        websocket_tickets = database["websocket_tickets"]
        await websocket_tickets.create_index("ticket_hash", unique=True)
        await websocket_tickets.create_index(
            "expires_at",
            expireAfterSeconds=0,
        )

        await database["otps"].create_index(
            [("user_id", 1), ("purpose", 1), ("created_at", -1)]
        )
        await database["otps"].create_index(
            "created_at",
            expireAfterSeconds=3600,
        )

        await database["recoveries"].create_index("flow_hash", unique=True)
        await database["recoveries"].create_index("recovery_hash")
        await database["recoveries"].create_index(
            "expires_at",
            expireAfterSeconds=0,
        )

        messages_collection = database["messages"]
        await messages_collection.create_index(
            [("sender_id", 1), ("receiver_id", 1), ("created_at", -1)]
        )
        await messages_collection.create_index(
            [("receiver_id", 1), ("sender_id", 1), ("created_at", -1)]
        )
        await messages_collection.create_index("expires_at")
        await messages_collection.create_index(
            [("receiver_id", 1), ("delivery_status", 1)]
        )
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

    except PyMongoError:
        logger.exception("Failed to connect to MongoDB or ensure indexes")
        raise

    logger.info("MongoDB connected successfully")


async def close_database():
    try:
        await client.close()
    except PyMongoError:
        logger.exception("Error while closing MongoDB connection")
        raise

    logger.info("MongoDB connection closed")
