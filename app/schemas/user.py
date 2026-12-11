from pydantic import BaseModel, EmailStr, Field, field_validator

from app.utils.auth_helpers import check_password_strength


class UserRegister(BaseModel):
    username: str = Field(
        min_length=3,
        max_length=30,
    )
    email: EmailStr
    password: str = Field(
        min_length=8,
        max_length=72,
    )

    @field_validator("password")
    @classmethod
    def strong_password(cls, password: str) -> str:
        return check_password_strength(password)


class UserResponse(BaseModel):
    id: str
    username: str
    email: str


class UserSettingsUpdate(BaseModel):
    read_receipts_enabled: bool | None = None
    notifications_enabled: bool | None = None
