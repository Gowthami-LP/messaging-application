from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class MessageCreate(BaseModel):
    receiver_id: str
    content: str = Field(
        min_length=1,
        max_length=5000,
    )
    reply_to: str | None = None
    expires_in_seconds: int | None = Field(default=None, ge=1, le=2592000)


class MessageUpdate(BaseModel):
    content: str = Field(
        min_length=1,
        max_length=5000,
    )


class MessageResponse(BaseModel):
    id: str
    conversation_id: str | None = None
    conversation_type: str = "direct"
    group_id: str | None = None
    sender_id: str
    receiver_id: str
    content: str
    edited: bool = False
    message_type: str = "text"
    delivery_status: str = "sent"
    created_at: datetime
    edited_at: datetime | None = None
    delivered_at: datetime | None = None
    read_at: datetime | None = None
    reply_to: str | None = None
    forwarded_from: str | None = None
    reactions: list[dict[str, str]] = Field(default_factory=list)
    expires_at: datetime | None = None
    attachment: dict[str, Any] | None = None
    is_starred: bool = False
    is_pinned: bool = False
    unread_by_me: bool = False
    delivery_by: dict[str, str] = Field(default_factory=dict)
    read_by: dict[str, Any] = Field(default_factory=dict)
