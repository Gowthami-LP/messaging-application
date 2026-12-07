import re

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.database.mongodb import database
from app.schemas.message import MessageResponse, MessageUpdate
from app.services.message_service import (
    delete_message_for_everyone,
    delete_message_for_me,
    edit_message,
)
from app.utils.dependencies import get_current_user

router = APIRouter(prefix="/messages", tags=["Messages"])
messages_collection = database["messages"]


@router.get("/search")
async def search_messages(
    q: str = Query(min_length=1, max_length=100),
    current_user: dict = Depends(get_current_user),
):
    user_id = str(current_user["_id"])
    cursor = (
        messages_collection.find(
            {
                "$or": [
                    {"sender_id": user_id},
                    {"receiver_id": user_id},
                ],
                "content": {
                    "$regex": re.escape(q),
                    "$options": "i",
                },
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
            }
        )
        .sort([("created_at", -1)])
        .limit(50)
    )
    results = await cursor.to_list(length=50)
    return [
        {
            "id": str(message["_id"]),
            "content": message["content"],
            "sender_id": message["sender_id"],
            "receiver_id": message["receiver_id"],
            "created_at": message["created_at"],
        }
        for message in results
    ]


@router.patch("/{message_id}", response_model=MessageResponse)
async def update_message(
    message_id: str,
    payload: MessageUpdate,
    current_user: dict = Depends(get_current_user),
):
    content = payload.content.strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Message content cannot be empty",
        )

    message = await edit_message(
        message_id,
        str(current_user["_id"]),
        content,
    )
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found or you are not its sender",
        )
    return _message_response(message)


@router.delete("/{message_id}/me")
async def remove_message_for_me(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    deleted = await delete_message_for_me(
        message_id,
        str(current_user["_id"]),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found",
        )
    return {"detail": "Message deleted for you"}


@router.delete("/{message_id}/everyone")
async def remove_message_for_everyone(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    deleted = await delete_message_for_everyone(
        message_id,
        str(current_user["_id"]),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found or you are not its sender",
        )
    return {"detail": "Message deleted for everyone"}


@router.get(
    "/{other_user_id}",
    response_model=list[MessageResponse],
)
async def get_chat_history(
    other_user_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    try:
        ObjectId(other_user_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID",
        ) from None

    current_user_id = str(current_user["_id"])
    messages = (
        await messages_collection.find(
            {
                "$or": [
                    {
                        "sender_id": current_user_id,
                        "receiver_id": other_user_id,
                    },
                    {
                        "sender_id": other_user_id,
                        "receiver_id": current_user_id,
                    },
                ],
                "deleted_for": {"$ne": current_user_id},
                "is_deleted_for_everyone": {"$ne": True},
            }
        )
        .sort([("created_at", -1), ("_id", -1)])
        .limit(limit)
        .to_list(length=limit)
    )
    messages.reverse()
    return [_message_response(message) for message in messages]


def _message_response(message: dict) -> MessageResponse:
    return MessageResponse(
        id=str(message["_id"]),
        sender_id=message["sender_id"],
        receiver_id=message["receiver_id"],
        content=message["content"],
        edited=message.get("edited", False),
        message_type=message.get("message_type", "text"),
        delivery_status=message.get(
            "delivery_status",
            message.get("status", "sent"),
        ),
        created_at=message["created_at"],
        edited_at=message.get("edited_at"),
    )
