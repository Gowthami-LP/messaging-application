from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import database
from app.schemas.conversation import ConversationCreate, ConversationResponse
from app.utils.dependencies import get_current_user

router = APIRouter(prefix="/conversations", tags=["Conversations"])
conversations_collection = database["conversations"]
users_collection = database["users"]


@router.post(
    "",
    response_model=ConversationResponse,
)
async def create_conversation(
    payload: ConversationCreate,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(payload.other_user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    if payload.other_user_id == user_id:
        raise HTTPException(
            status_code=400,
            detail="You cannot create a conversation with yourself",
        )

    other_user = await users_collection.find_one(
        {"_id": ObjectId(payload.other_user_id)}
    )
    if other_user is None:
        raise HTTPException(status_code=404, detail="User not found")

    participants = sorted([user_id, payload.other_user_id])
    participant_key = ":".join(participants)
    conversation = await conversations_collection.find_one(
        {
            "$or": [
                {"participant_key": participant_key},
                {
                    "participants": {
                        "$all": participants,
                        "$size": 2,
                    }
                },
            ]
        }
    )
    if conversation is not None:
        return _conversation_response(conversation, created=False)

    now = datetime.now(UTC)
    document = {
        "participants": participants,
        "participant_key": participant_key,
        "read_state": {
            participant_id: {
                "unread": False,
                "last_read_at": now,
            }
            for participant_id in participants
        },
        "created_at": now,
    }
    try:
        result = await conversations_collection.insert_one(document)
    except DuplicateKeyError:
        conversation = await conversations_collection.find_one(
            {"participant_key": participant_key}
        )
        if conversation is None:
            raise
        return _conversation_response(conversation, created=False)

    document["_id"] = result.inserted_id
    return _conversation_response(document, created=True)


def _conversation_response(
    conversation: dict,
    *,
    created: bool,
) -> ConversationResponse:
    return ConversationResponse(
        conversation_id=str(conversation["_id"]),
        participants=conversation["participants"],
        created_at=conversation["created_at"],
        created=created,
    )


@router.post("/{conversation_id}/unread")
async def mark_unread(
    conversation_id: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID")

    result = await conversations_collection.update_one(
        {
            "_id": ObjectId(conversation_id),
            "participants": user_id,
        },
        {
            "$set": {
                f"read_state.{user_id}.unread": True,
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"message": "Conversation marked as unread"}
