from datetime import datetime

from pydantic import BaseModel, Field


class ConversationCreate(BaseModel):
    other_user_id: str


class ConversationResponse(BaseModel):
    conversation_id: str
    participants: list[str]
    created_at: datetime
    created: bool
    disappearing_seconds: int | None = None


class DisappearingSettingsRequest(BaseModel):
    disappearing_seconds: int | None = Field(default=None, ge=0, le=2592000)
