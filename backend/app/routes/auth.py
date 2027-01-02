import json
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pymongo.errors import DuplicateKeyError
from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config.settings import settings
from app.database import mongodb
from app.database.mongodb import database
from app.routes.security import QUESTIONS, get_answers
from app.schemas.auth import (
    ChangePasswordRequest,
    EmailRequest,
    LoginRequest,
    OtpRequest,
    PasskeyCeremonyRequest,
    RefreshRequest,
    ResetPasswordRequest,
    VerifyAnswersRequest,
)
from app.schemas.user import UserRegister, UserResponse
from app.services import session_service
from app.services.email_service import send_otp_email
from app.services.otp_service import consume_otp, issue_otp
from app.utils.auth_helpers import generate_token, hash_token, rate_limit
from app.utils.dependencies import get_current_user
from app.utils.logging_config import log_activity
from app.utils.security import hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["Authentication"])
users_collection = database["users"]
PASSKEY_CHALLENGE_TTL = timedelta(minutes=5)
BAD_CODE = "Invalid or expired code"
BAD_RECOVERY = "Recovery failed or expired. Start again."
BAD_PASSKEY = "Passkey verification failed or expired. Please try again."


def limited(limit: int):
    return [Depends(rate_limit(limit))]


async def _log_signup(email: str, outcome: str) -> None:
    await mongodb.database["signup_attempts"].insert_one(
        {"email": email, "status": outcome, "created_at": datetime.now(UTC)}
    )


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserResponse,
    dependencies=limited(5),
)
async def register_user(user: UserRegister, tasks: BackgroundTasks):
    """Create a new user account and send an email verification OTP code."""
    email = str(user.email)
    duplicate = HTTPException(409, "Email or username already exists")
    if await users_collection.find_one(
        {"$or": [{"email": email}, {"username": user.username}]}
    ):
        await _log_signup(email, "duplicate")
        raise duplicate

    try:
        result = await users_collection.insert_one(
            {
                "username": user.username,
                "email": email,
                "password": hash_password(user.password),
                "is_verified": False,
                "is_active": True,
                "created_at": datetime.now(UTC),
            }
        )
    except DuplicateKeyError:
        raise duplicate from None
    await _log_signup(email, "success")

    user_id = str(result.inserted_id)
    log_activity("auth_register", user_id=user_id, details={"username": user.username})
    otp = await issue_otp(user_id, "verify")
    if otp:
        tasks.add_task(send_otp_email, email, otp, "verify")
    return UserResponse(id=user_id, username=user.username, email=email)


@router.post("/verify-email", dependencies=limited(10))
async def verify_email(payload: OtpRequest):
    """Verify a user's email address using the 6-digit OTP sent on signup."""
    account = await users_collection.find_one({"email": str(payload.email)})
    if (
        account is None
        or account.get("is_verified", True)
        or not await consume_otp(str(account["_id"]), "verify", payload.otp)
    ):
        raise HTTPException(400, BAD_CODE)
    await users_collection.update_one(
        {"_id": account["_id"]}, {"$set": {"is_verified": True}}
    )
    log_activity("auth_email_verified", user_id=str(account["_id"]))
    return {"message": "Email verified. You can now sign in."}


@router.post("/resend-verification", dependencies=limited(5))
async def resend_verification_code(payload: EmailRequest, tasks: BackgroundTasks):
    """Issue and send a new email verification OTP if the account is still unverified."""
    email = str(payload.email)
    account = await users_collection.find_one({"email": email})
    if account and not account.get("is_verified", True):
        otp = await issue_otp(str(account["_id"]), "verify")
        if otp:
            tasks.add_task(send_otp_email, email, otp, "verify")
    return {"message": "If the account needs verification, a code will be sent."}


@router.post("/login", dependencies=limited(10))
async def login_user(payload: LoginRequest):
    """Authenticate by email or username and password, returning session tokens."""
    identifier = payload.username_or_email.strip()
    account = await users_collection.find_one({"email": identifier})
    if account is None:
        account = await users_collection.find_one({"username": identifier})
    if account is None or not verify_password(payload.password, account["password"]):
        raise HTTPException(
            status_code=401,
            detail="Invalid email/username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await _create_login_session(account)


async def _create_login_session(account: dict) -> dict:
    """Create the same application session for password and passkey logins."""
    # Accounts created before this feature have no flag and stay usable.
    if not account.get("is_verified", True):
        raise HTTPException(403, "Please verify your email first")
    if not account.get("is_active", True):
        raise HTTPException(403, "This account is disabled")

    user_id = str(account["_id"])
    tokens = await session_service.create_session(user_id)
    tokens["security_setup_required"] = await get_answers(user_id) is None
    log_activity("auth_login", user_id=user_id)
    return tokens


@router.post("/passkeys/register/options", dependencies=limited(5))
async def passkey_registration_options(
    current_user: dict = Depends(get_current_user),
):
    """Create a short-lived WebAuthn challenge for an authenticated user's passkey."""
    user_id = str(current_user["_id"])
    saved_passkeys = (
        await mongodb.database["passkeys"]
        .find({"user_id": user_id})
        .to_list(length=100)
    )
    options = generate_registration_options(
        rp_id=settings.PASSKEY_RP_ID,
        rp_name=settings.PASSKEY_RP_NAME,
        user_id=current_user["_id"].binary,
        user_name=current_user["username"],
        user_display_name=current_user["username"],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=bytes(item["credential_id"]))
            for item in saved_passkeys
        ],
    )
    public_key = json.loads(options_to_json(options))
    await mongodb.database["passkey_challenges"].insert_one(
        {
            "challenge": public_key["challenge"],
            "user_id": user_id,
            "purpose": "register",
            "expires_at": datetime.now(UTC) + PASSKEY_CHALLENGE_TTL,
        }
    )
    return {"challenge": public_key["challenge"], "publicKey": public_key}


@router.post("/passkeys/register/verify", dependencies=limited(5))
async def verify_passkey_registration(
    payload: PasskeyCeremonyRequest,
    current_user: dict = Depends(get_current_user),
):
    """Verify a passkey enrollment and save its public key for future logins."""
    user_id = str(current_user["_id"])
    challenge = await mongodb.database["passkey_challenges"].find_one_and_delete(
        {
            "challenge": payload.challenge,
            "user_id": user_id,
            "purpose": "register",
            "expires_at": {"$gt": datetime.now(UTC)},
        }
    )
    if challenge is None:
        raise HTTPException(400, BAD_PASSKEY)
    try:
        verified = verify_registration_response(
            credential=payload.credential,
            expected_challenge=base64url_to_bytes(payload.challenge),
            expected_rp_id=settings.PASSKEY_RP_ID,
            expected_origin=settings.PASSKEY_ORIGIN,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise HTTPException(400, BAD_PASSKEY) from None

    try:
        await mongodb.database["passkeys"].insert_one(
            {
                "credential_id": verified.credential_id,
                "public_key": verified.credential_public_key,
                "sign_count": verified.sign_count,
                "user_id": user_id,
                "created_at": datetime.now(UTC),
            }
        )
    except DuplicateKeyError:
        raise HTTPException(409, "This passkey is already registered") from None
    return {"message": "Passkey added. You can now sign in with it."}


@router.post("/passkeys/login/options", dependencies=limited(10))
async def passkey_login_options():
    """Create a discoverable-credential challenge without asking for an account name."""
    options = generate_authentication_options(
        rp_id=settings.PASSKEY_RP_ID,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    public_key = json.loads(options_to_json(options))
    await mongodb.database["passkey_challenges"].insert_one(
        {
            "challenge": public_key["challenge"],
            "purpose": "login",
            "expires_at": datetime.now(UTC) + PASSKEY_CHALLENGE_TTL,
        }
    )
    return {"challenge": public_key["challenge"], "publicKey": public_key}


@router.post("/passkeys/login/verify", dependencies=limited(10))
async def verify_passkey_login(payload: PasskeyCeremonyRequest):
    """Verify a discoverable passkey assertion and create the user's app session."""
    challenge = await mongodb.database["passkey_challenges"].find_one_and_delete(
        {
            "challenge": payload.challenge,
            "purpose": "login",
            "expires_at": {"$gt": datetime.now(UTC)},
        }
    )
    credential_id = payload.credential.get("id")
    if challenge is None or not isinstance(credential_id, str):
        raise HTTPException(401, BAD_PASSKEY)

    try:
        credential_id_bytes = base64url_to_bytes(credential_id)
    except (ValueError, TypeError):
        raise HTTPException(401, BAD_PASSKEY) from None
    credential = await mongodb.database["passkeys"].find_one(
        {"credential_id": credential_id_bytes}
    )
    if credential is None:
        raise HTTPException(401, BAD_PASSKEY)
    try:
        verified = verify_authentication_response(
            credential=payload.credential,
            expected_challenge=base64url_to_bytes(payload.challenge),
            expected_rp_id=settings.PASSKEY_RP_ID,
            expected_origin=settings.PASSKEY_ORIGIN,
            credential_public_key=bytes(credential["public_key"]),
            credential_current_sign_count=credential["sign_count"],
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise HTTPException(401, BAD_PASSKEY) from None

    await mongodb.database["passkeys"].update_one(
        {"_id": credential["_id"]},
        {
            "$max": {"sign_count": verified.new_sign_count},
            "$set": {"last_used_at": datetime.now(UTC)},
        },
    )
    account = await users_collection.find_one({"_id": ObjectId(credential["user_id"])})
    if account is None:
        raise HTTPException(401, BAD_PASSKEY)
    return await _create_login_session(account)


@router.get("/me")
async def get_authenticated_user(current_user: dict = Depends(get_current_user)):
    """Return basic identity fields for the currently authenticated session."""
    return {
        "id": str(current_user["_id"]),
        "username": current_user["username"],
        "email": current_user["email"],
    }


@router.post("/refresh", dependencies=limited(20))
async def refresh_session_tokens(payload: RefreshRequest):
    """Rotate a valid refresh token and issue a new access/refresh token pair.

    Reusing a previously rotated token revokes the entire session.
    """
    tokens = await session_service.rotate(payload.refresh_token)
    if tokens is None:
        raise HTTPException(401, "Invalid or expired refresh token")
    return tokens


@router.post("/logout")
async def logout_current_session(current_user: dict = Depends(get_current_user)):
    """Revoke the current login session and close its WebSocket connection."""
    user_id = str(current_user["_id"])
    await session_service.revoke(user_id, current_user["_session_id"])
    log_activity("auth_logout", user_id=user_id)
    return {"message": "Logged out"}


async def _recoverable_account(email: str) -> dict | None:
    account = await users_collection.find_one({"email": email})
    if (
        account
        and account.get("is_verified", True)
        and account.get("is_active", True)
        and await get_answers(str(account["_id"]))
    ):
        return account
    return None


@router.post("/forgot-password", dependencies=limited(5))
async def request_password_reset(payload: EmailRequest, tasks: BackgroundTasks):
    """Start password recovery by sending a reset OTP if an eligible account exists."""
    email = str(payload.email)
    account = await _recoverable_account(email)
    if account:
        otp = await issue_otp(str(account["_id"]), "reset")
        if otp:
            tasks.add_task(send_otp_email, email, otp, "reset")
    return {
        "message": "If an eligible account exists, recovery instructions will be sent."
    }


@router.post("/verify-reset-otp", dependencies=limited(10))
async def verify_password_reset_otp(payload: OtpRequest):
    """Validate the password reset OTP and return a flow token with security questions."""
    account = await _recoverable_account(str(payload.email))
    if account is None or not await consume_otp(
        str(account["_id"]), "reset", payload.otp
    ):
        raise HTTPException(400, BAD_CODE)

    user_id = str(account["_id"])
    recoveries = mongodb.database["recoveries"]
    await recoveries.update_many({"user_id": user_id}, {"$set": {"used": True}})
    flow_token = generate_token()
    await recoveries.insert_one(
        {
            "user_id": user_id,
            "flow_hash": hash_token(flow_token),
            "recovery_hash": None,
            "attempts": 0,
            "used": False,
            "expires_at": datetime.now(UTC)
            + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        }
    )
    answers = (await get_answers(user_id))["answers"]
    return {
        "flow_token": flow_token,
        "questions": [
            {"id": a["question_id"], "question_text": QUESTIONS[a["question_id"]]}
            for a in answers
        ],
    }


@router.post("/verify-security-answers", dependencies=limited(10))
async def verify_security_answers(payload: VerifyAnswersRequest):
    """Verify answers to the user's security questions and issue a recovery token."""
    recoveries = mongodb.database["recoveries"]
    record = await recoveries.find_one_and_update(
        {
            "flow_hash": hash_token(payload.flow_token),
            "recovery_hash": None,
            "used": False,
            "expires_at": {"$gt": datetime.now(UTC)},
            "attempts": {"$lt": settings.SECURITY_ANSWER_MAX_ATTEMPTS},
        },
        {"$inc": {"attempts": 1}},
    )
    if record is None:
        raise HTTPException(400, BAD_RECOVERY)

    saved = await get_answers(record["user_id"])
    if saved is None:
        raise HTTPException(400, BAD_RECOVERY)
    hashes = {a["question_id"]: a["answer_hash"] for a in saved["answers"]}
    if set(hashes) != {a.question_id for a in payload.answers} or not all(
        [verify_password(a.answer, hashes[a.question_id]) for a in payload.answers]  # noqa: C419
    ):
        raise HTTPException(400, "Security answers do not match")

    recovery_token = generate_token()
    result = await recoveries.update_one(
        {"_id": record["_id"], "recovery_hash": None, "used": False},
        {"$set": {"recovery_hash": hash_token(recovery_token)}},
    )
    if result.modified_count != 1:
        raise HTTPException(400, BAD_RECOVERY)
    return {"recovery_token": recovery_token}


async def _set_password(account: dict, new_password: str) -> None:
    """Save the new password and end every session and pending recovery."""
    if verify_password(new_password, account["password"]):
        raise HTTPException(400, "New password must be different from the current one")
    user_id = str(account["_id"])
    await users_collection.update_one(
        {"_id": account["_id"]}, {"$set": {"password": hash_password(new_password)}}
    )
    await mongodb.database["recoveries"].update_many(
        {"user_id": user_id}, {"$set": {"used": True}}
    )
    await mongodb.database["otps"].update_many(
        {"user_id": user_id, "purpose": "reset"}, {"$set": {"used": True}}
    )
    await session_service.revoke(user_id)
    log_activity("auth_password_updated", user_id=user_id)


@router.post("/reset-password", dependencies=limited(10))
async def reset_password(payload: ResetPasswordRequest):
    """Set a new password using a one-time recovery token and revoke all active sessions."""
    recoveries = mongodb.database["recoveries"]
    query = {
        "recovery_hash": hash_token(payload.recovery_token),
        "used": False,
        "expires_at": {"$gt": datetime.now(UTC)},
    }
    record = await recoveries.find_one(query)
    if record is None:
        raise HTTPException(400, BAD_RECOVERY)
    account = await users_collection.find_one({"_id": ObjectId(record["user_id"])})
    if account is None:
        raise HTTPException(400, BAD_RECOVERY)
    if verify_password(payload.new_password, account["password"]):
        raise HTTPException(400, "New password must be different from the current one")
    # Claim the token atomically so that it works only once.
    claimed = await recoveries.update_one(query, {"$set": {"used": True}})
    if claimed.modified_count != 1:
        raise HTTPException(400, BAD_RECOVERY)
    await _set_password(account, payload.new_password)
    return {"message": "Password reset. Please sign in again."}


@router.post("/change-password", dependencies=limited(5))
async def change_password(
    payload: ChangePasswordRequest,
    current_user: dict = Depends(get_current_user),
):
    """Change the authenticated user's password after verifying the current password."""
    if not verify_password(payload.current_password, current_user["password"]):
        raise HTTPException(400, "Current password is incorrect")
    await _set_password(current_user, payload.new_password)
    return {"message": "Password changed. Please sign in again."}
