from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app.database.mongodb import database
from app.schemas.message import MessageCreate
from app.services import session_service, websocket_ticket_service
from app.services.message_service import (
    create_message,
    deliver_message_realtime,
    get_or_create_direct_conversation,
    mark_messages_read,
    mark_pending_delivered,
    resolve_disappearing_expiry,
)
from app.utils.auth_helpers import rate_limit
from app.utils.dependencies import get_current_user
from app.utils.logging_config import log_activity
from app.websocket.connection_manager import manager

router = APIRouter()
users_collection = database["users"]


@router.post(
    "/auth/ws-ticket",
    dependencies=[Depends(rate_limit(30))],
)
async def create_websocket_ticket(
    current_user: dict = Depends(get_current_user),
):
    """Issue a short-lived WebSocket ticket for the current login session."""
    if not current_user.get("is_active", True):
        raise HTTPException(status_code=403, detail="This account is disabled")

    ticket = await websocket_ticket_service.create_ticket(
        user_id=str(current_user["_id"]),
        session_id=current_user["_session_id"],
    )

    return {
        "ticket": ticket,
        "expires_in": websocket_ticket_service.WEBSOCKET_TICKET_TTL_SECONDS,
    }


@router.websocket("/ws")
async def handle_chat_websocket(websocket: WebSocket):
    """Handle real-time messaging using a single-use WebSocket ticket."""
    ticket = websocket.query_params.get("ticket")
    ticket_record = await websocket_ticket_service.consume_ticket(ticket or "")

    if ticket_record is None:
        await websocket.close(code=1008)
        return

    user_id = ticket_record.get("user_id", "")
    session_id = ticket_record.get("session_id", "")

    if not ObjectId.is_valid(user_id) or not ObjectId.is_valid(session_id):
        await websocket.close(code=1008)
        return

    # A ticket must not work after its login session has been revoked.
    if not await session_service.is_active(session_id, user_id):
        await websocket.close(code=1008)
        return

    user = await users_collection.find_one({"_id": ObjectId(user_id)})

    if user is None or not user.get("is_active", True):
        await websocket.close(code=1008)
        return

    websocket.state.session_id = session_id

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

            if user_id in recipient.get("blocked_users", []):
                await websocket.send_json({"error": "You cannot message this user"})
                continue

            if receiver_id in user.get("blocked_users", []):
                await websocket.send_json(
                    {"error": "Unblock this user before messaging"}
                )
                continue

            expires_at = await resolve_disappearing_expiry(
                user_id,
                receiver_id,
                message_data.expires_in_seconds,
            )

            conversation = await get_or_create_direct_conversation(
                user_id,
                receiver_id,
            )

            message_document = await create_message(
                user_id,
                receiver_id,
                content,
                reply_to=message_data.reply_to,
                expires_at=expires_at,
                conversation_id=str(conversation["_id"]),
            )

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
