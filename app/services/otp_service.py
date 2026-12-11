"""One-time codes with expiry, cooldown, hourly cap, attempt limit and single use."""

import hmac
from datetime import UTC, datetime, timedelta

from app.config.settings import settings
from app.database import mongodb
from app.utils.auth_helpers import generate_otp, hash_otp


async def issue_otp(user_id: str, purpose: str) -> str | None:
    """Return a new code, or None if the user has to wait."""
    otps = mongodb.database["otps"]
    now = datetime.now(UTC)
    owner = {"user_id": user_id, "purpose": purpose}
    cooldown = timedelta(seconds=settings.OTP_RESEND_COOLDOWN_SECONDS)

    last_hour = {**owner, "created_at": {"$gt": now - timedelta(hours=1)}}
    if await otps.count_documents(last_hour) >= settings.OTP_MAX_PER_HOUR:
        return None
    if await otps.count_documents({**owner, "created_at": {"$gt": now - cooldown}}):
        return None

    await otps.update_many({**owner, "used": False}, {"$set": {"used": True}})
    otp = generate_otp()
    await otps.insert_one(
        {
            **owner,
            "otp_hash": hash_otp(otp, user_id, purpose),
            "attempts": 0,
            "used": False,
            "created_at": now,
            "expires_at": now + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        }
    )
    return otp


async def consume_otp(user_id: str, purpose: str, otp: str) -> bool:
    otps = mongodb.database["otps"]
    # Counting the attempt and reading the code happen in one atomic step.
    record = await otps.find_one_and_update(
        {
            "user_id": user_id,
            "purpose": purpose,
            "used": False,
            "expires_at": {"$gt": datetime.now(UTC)},
            "attempts": {"$lt": settings.OTP_MAX_ATTEMPTS},
        },
        {"$inc": {"attempts": 1}},
    )
    if record is None or not hmac.compare_digest(
        record["otp_hash"], hash_otp(otp, user_id, purpose)
    ):
        return False
    result = await otps.update_one(
        {"_id": record["_id"], "used": False}, {"$set": {"used": True}}
    )
    return result.modified_count == 1
