from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    EmailStr,
    Field,
    StringConstraints,
    model_validator,
)

from app.utils.auth_helpers import check_password_strength, normalize_answer

Otp = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]
NewPassword = Annotated[str, AfterValidator(check_password_strength)]


class EmailRequest(BaseModel):
    email: EmailStr


class OtpRequest(BaseModel):
    email: EmailStr
    otp: Otp


class LoginRequest(BaseModel):
    # Accepts "username_or_email", and still accepts the old "email" field.
    username_or_email: str = Field(
        min_length=3,
        max_length=254,
        validation_alias=AliasChoices("username_or_email", "email"),
    )
    password: str = Field(max_length=72)


class PasskeyCeremonyRequest(BaseModel):
    challenge: str = Field(min_length=16, max_length=256)
    credential: dict[str, Any]


class RefreshRequest(BaseModel):
    refresh_token: str = Field(max_length=256)


class _NewPasswordPair(BaseModel):
    new_password: NewPassword
    confirm_password: str

    @model_validator(mode="after")
    def passwords_match(self):
        if self.new_password != self.confirm_password:
            raise ValueError("Passwords do not match")
        return self


class ResetPasswordRequest(_NewPasswordPair):
    recovery_token: str = Field(max_length=256)


class ChangePasswordRequest(_NewPasswordPair):
    current_password: str = Field(max_length=256)


def _clean_answer(value: str) -> str:
    value = normalize_answer(value)
    if len(value) < 2 or len(value.encode("utf-8")) > 72:
        raise ValueError("Each answer must be 2 to 72 characters")
    return value


class Answer(BaseModel):
    question_id: int
    answer: Annotated[str, Field(max_length=200), AfterValidator(_clean_answer)]


class AnswerSet(BaseModel):
    answers: list[Answer] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def distinct_questions(self):
        if len({item.question_id for item in self.answers}) != 3:
            raise ValueError("Choose three different questions")
        return self


class SecuritySetupRequest(AnswerSet):
    current_password: str | None = Field(default=None, max_length=256)


class VerifyAnswersRequest(AnswerSet):
    flow_token: str = Field(max_length=256)
