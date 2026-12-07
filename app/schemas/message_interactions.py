from pydantic import BaseModel, Field


class ReplyRequest(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


class ForwardRequest(BaseModel):
    receiver_id: str


class ReactionRequest(BaseModel):
    emoji: str = Field(min_length=1, max_length=16)
