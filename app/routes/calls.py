from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.database.mongodb import database
from app.utils.dependencies import get_current_user
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/calls", tags=["Voice Calls"])
users_collection = database["users"]
conversations_collection = database["conversations"]


class CallSignal(BaseModel):
    to: str
    type: Literal["call_offer", "call_answer", "call_ice", "call_end", "call_reject"]
    offer: dict | None = None
    answer: dict | None = None
    candidate: dict | None = None


@router.post("/signal")
async def send_call_signal(
    payload: CallSignal, current_user: dict = Depends(get_current_user)
):
    """Relay a WebRTC call signaling event (offer, answer, ICE, reject, or end).

    Requires an existing direct conversation between both users, no block
    between them, and an active WebSocket connection for the recipient.
    """
    sender_id = str(current_user["_id"])
    if not ObjectId.is_valid(payload.to) or payload.to == sender_id:
        raise HTTPException(status_code=400, detail="Invalid call recipient")
    recipient = await users_collection.find_one({"_id": ObjectId(payload.to)})
    if recipient is None:
        raise HTTPException(status_code=404, detail="Call recipient not found")
    direct_conversation = await conversations_collection.find_one(
        {
            "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
            "participants": {"$all": [sender_id, payload.to], "$size": 2},
        }
    )
    if direct_conversation is None:
        raise HTTPException(
            status_code=403, detail="Calls require an existing direct conversation"
        )
    sender = await users_collection.find_one(
        {"_id": ObjectId(sender_id)}, {"blocked_users": 1}
    )
    if sender_id in recipient.get("blocked_users", []) or payload.to in (
        sender or {}
    ).get("blocked_users", []):
        raise HTTPException(status_code=403, detail="Calling is blocked for this user")

    signal = payload.model_dump(exclude_none=True)
    signal["from"] = sender_id
    if not await manager.send_personal_message(payload.to, signal):
        raise HTTPException(status_code=409, detail="Call recipient is offline")
    return {"sent": True, "to": payload.to, "type": payload.type}
