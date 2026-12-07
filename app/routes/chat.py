from datetime import UTC, datetime

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError

from app.database.mongodb import database
from app.schemas.message import MessageCreate
from app.services.message_service import create_message, messages_collection
from app.utils.security import decode_access_token
from app.websocket.connection_manager import manager

router = APIRouter()
users_collection = database["users"]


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

            message_document = await create_message(
                user_id,
                receiver_id,
                content,
            )

            delivered = await manager.send_personal_message(
                receiver_id,
                {
                    "id": str(message_document["_id"]),
                    "sender_id": user_id,
                    "receiver_id": receiver_id,
                    "content": content,
                    "message_type": "text",
                    "edited": False,
                    "delivery_status": "sent",
                    "created_at": message_document["created_at"].isoformat(),
                },
            )
            if delivered:
                await messages_collection.update_one(
                    {"_id": message_document["_id"]},
                    {
                        "$set": {
                            "delivery_status": "delivered",
                            "delivered_at": datetime.now(UTC),
                        }
                    },
                )
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(user_id, websocket)
