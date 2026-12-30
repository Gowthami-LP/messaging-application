from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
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
from app.utils.dependencies import resolve_user_from_token
from app.utils.logging_config import log_activity
from app.websocket.connection_manager import manager

router = APIRouter()
users_collection = database["users"]


@router.websocket("/ws")
async def handle_chat_websocket(websocket: WebSocket):
    """Handle real-time direct messaging, typing indicators, and read receipts.

    Authenticates via the `token` query parameter, marks pending messages as
    delivered on connect, and enforces recipient/sender block checks.
    """
    token = websocket.query_params.get("token")

    try:
        user = await resolve_user_from_token(token or "")
    except HTTPException:
        await websocket.close(code=1008)
        return

    user_id = str(user["_id"])
    websocket.state.session_id = user["_session_id"]

    await manager.connect(user_id, websocket)
    log_activity("ws_connected", user_id=user_id)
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

            # Handle read receipts
            if event_type == "read_receipt":
                await mark_messages_read(
                    user_id,
                    other_user_id=data.get("other_user_id"),
                    message_id=data.get("message_id"),
                )
                log_activity(
                    "ws_read_receipt",
                    user_id=user_id,
                    details={
                        "other_user_id": data.get("other_user_id"),
                        "message_id": data.get("message_id"),
                    },
                )
                continue

            # Handle typing indicators
            if event_type == "typing":
                target_id = data.get("receiver_id")

                if isinstance(target_id, str) and ObjectId.is_valid(target_id):
                    await manager.send_personal_message(
                        target_id,
                        {
                            "type": "typing",
                            "sender_id": user_id,
                            "is_typing": bool(data.get("is_typing", False)),
                        },
                    )
                continue

            # Validate incoming message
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

            # Validate receiver ID
            try:
                receiver_object_id = ObjectId(receiver_id)
            except (InvalidId, TypeError):
                await websocket.send_json({"error": "Invalid receiver ID"})
                continue

            # Check whether receiver exists
            recipient = await users_collection.find_one({"_id": receiver_object_id})

            if recipient is None:
                await websocket.send_json({"error": "Receiver not found"})
                continue

            if user_id in recipient.get("blocked_users", []):
                await websocket.send_json({"error": "You cannot message this user"})
                continue

            if receiver_id in user.get("blocked_users", []):
                await websocket.send_json(
                    {"error": "Unblock this user before messaging"}
                )
                continue

            # Resolve disappearing-message expiry
            expires_at = await resolve_disappearing_expiry(
                user_id,
                receiver_id,
                message_data.expires_in_seconds,
            )

            # Get or create the direct conversation
            conversation = await get_or_create_direct_conversation(
                user_id,
                receiver_id,
            )

            # Save message with its conversation ID
            message_document = await create_message(
                user_id,
                receiver_id,
                content,
                reply_to=message_data.reply_to,
                expires_at=expires_at,
                conversation_id=str(conversation["_id"]),
            )

            # Deliver message through WebSocket
            await deliver_message_realtime(message_document)
            log_activity(
                "ws_message_sent",
                user_id=user_id,
                details={
                    "message_id": str(message_document["_id"]),
                    "receiver_id": receiver_id,
                },
            )

    except WebSocketDisconnect:
        pass

    finally:
        manager.disconnect(user_id, websocket)
        log_activity("ws_disconnected", user_id=user_id)
