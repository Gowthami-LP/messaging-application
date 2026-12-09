from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError

from app.database.mongodb import database
from app.schemas.message import MessageCreate
from app.services.message_service import (
    create_message,
    deliver_message_realtime,
    get_or_create_direct_conversation,
    mark_messages_read,
    mark_pending_delivered,
    resolve_disappearing_expiry,
)
from app.utils.security import decode_access_token
from app.websocket.connection_manager import manager

router = APIRouter()
users_collection = database["users"]
conversations_collection = database["conversations"]


async def is_direct_peer(user_id: str, peer_id: str) -> bool:
    return (
        await conversations_collection.find_one(
            {
                "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
                "participants": {"$all": [user_id, peer_id], "$size": 2},
            }
        )
        is not None
    )


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    token = websocket.query_params.get("token")
    try:
        if not token:
            raise InvalidTokenError("Missing token")
        payload = decode_access_token(token)
        user_id = payload.get("sub")
        if not user_id:
            raise InvalidTokenError("Missing subject")
        object_id = ObjectId(user_id)
    except (InvalidTokenError, InvalidId, TypeError):
        await websocket.close(code=1008)
        return

    user = await users_collection.find_one({"_id": object_id})
    if user is None:
        await websocket.close(code=1008)
        return

    await manager.connect(user_id, websocket)
    await mark_pending_delivered(user_id)

    try:
        while True:
            try:
                data = await websocket.receive_json()
            except ValueError:
                await websocket.send_json({"error": "Message must be valid JSON"})
                continue

            if not isinstance(data, dict):
                await websocket.send_json({"error": "Message must be a JSON object"})
                continue

            event_type = data.get("type", "message")

            if event_type in {
                "call_offer",
                "call_answer",
                "call_ice",
                "call_end",
                "call_reject",
            }:
                target_id = data.get("to")
                if not isinstance(target_id, str) or not ObjectId.is_valid(target_id):
                    await websocket.send_json(
                        {"type": "call_error", "detail": "Invalid call recipient"}
                    )
                    continue
                if target_id == user_id or not await is_direct_peer(user_id, target_id):
                    await websocket.send_json(
                        {
                            "type": "call_error",
                            "detail": "Call recipient is not a conversation participant",
                        }
                    )
                    continue
                if await manager.send_personal_message(
                    target_id, {**data, "from": user_id}
                ):
                    continue
                await websocket.send_json(
                    {"type": "call_error", "detail": "User is offline"}
                )
                continue

            if event_type == "presence_check":
                target_id = data.get("user_id")
                await websocket.send_json(
                    {
                        "type": "presence",
                        "user_id": target_id,
                        "online": target_id in manager.active_connections,
                    }
                )
                continue

            if event_type == "read_receipt":
                peer_id = data.get("other_user_id")
                conversation = (
                    await conversations_collection.find_one(
                        {
                            "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
                            "participants": {"$all": [user_id, peer_id], "$size": 2},
                        }
                    )
                    if isinstance(peer_id, str)
                    else None
                )
                if conversation is None:
                    await websocket.send_json(
                        {"error": "Not a participant in this conversation"}
                    )
                    continue
                await mark_messages_read(
                    user_id,
                    conversation_id=str(conversation["_id"]),
                    message_id=data.get("message_id"),
                )
                continue

            if event_type == "typing":
                target_id = data.get("receiver_id")
                if (
                    isinstance(target_id, str)
                    and ObjectId.is_valid(target_id)
                    and await is_direct_peer(user_id, target_id)
                ):
                    await manager.send_personal_message(
                        target_id,
                        {
                            "type": "typing",
                            "sender_id": user_id,
                            "is_typing": bool(data.get("is_typing", False)),
                        },
                    )
                continue

            try:
                message_data = MessageCreate.model_validate(data)
            except ValidationError:
                await websocket.send_json({"error": "Invalid message data"})
                continue

            receiver_id = message_data.receiver_id
            content = message_data.content.strip()
            if not content or len(content) > 5000:
                await websocket.send_json(
                    {"error": "Message must contain 1 to 5000 characters"}
                )
                continue

            try:
                receiver_object_id = ObjectId(receiver_id)
            except (InvalidId, TypeError):
                await websocket.send_json({"error": "Invalid receiver ID"})
                continue

            recipient = await users_collection.find_one({"_id": receiver_object_id})
            if recipient is None:
                await websocket.send_json({"error": "Receiver not found"})
                continue
            sender = await users_collection.find_one(
                {"_id": object_id}, {"blocked_users": 1}
            )
            if receiver_id in recipient.get("blocked_users", []) or receiver_id in (
                sender or {}
            ).get("blocked_users", []):
                await websocket.send_json(
                    {"error": "Messaging is blocked for this user"}
                )
                continue

            expires_at = await resolve_disappearing_expiry(
                user_id,
                receiver_id,
                message_data.expires_in_seconds,
            )
            message_document = await create_message(
                user_id,
                receiver_id,
                content,
                reply_to=message_data.reply_to,
                expires_at=expires_at,
                conversation_id=str(
                    (await get_or_create_direct_conversation(user_id, receiver_id))[
                        "_id"
                    ]
                ),
            )
            await deliver_message_realtime(message_document)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(user_id, websocket)
