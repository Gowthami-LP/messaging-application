from datetime import datetime

from pydantic import BaseModel, Field


class MessageCreate(BaseModel):
    receiver_id: str
    content: str = Field(
        min_length=1,
        max_length=5000,
    )


class MessageUpdate(BaseModel):
    content: str = Field(
        min_length=1,
        max_length=5000,
    )


class MessageResponse(BaseModel):
    id: str
    sender_id: str
    receiver_id: str
    content: str
    edited: bool = False
    message_type: str = "text"
    delivery_status: str = "sent"
    created_at: datetime
    edited_at: datetime | None = None
