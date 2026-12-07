from datetime import datetime

from pydantic import BaseModel


class ConversationCreate(BaseModel):
    other_user_id: str


class ConversationResponse(BaseModel):
    conversation_id: str
    participants: list[str]
    created_at: datetime
    created: bool
