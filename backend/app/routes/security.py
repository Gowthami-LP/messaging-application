from fastapi import APIRouter, Depends, HTTPException

from app.database import mongodb
from app.schemas.auth import SecuritySetupRequest
from app.utils.auth_helpers import rate_limit
from app.utils.dependencies import get_current_user
from app.utils.security import hash_password, verify_password

router = APIRouter(prefix="/security", tags=["Security questions"])

QUESTIONS = {
    1: "What was your childhood nickname?",
    2: "What was your first school name?",
    3: "What was your college name?",
    4: "What was your childhood best friend's name?",
    5: "What was your first pet's name?",
}


async def get_answers(user_id: str) -> dict | None:
    # A separate collection, so answer hashes can never appear in user listings.
    return await mongodb.database["security_answers"].find_one({"_id": user_id})


@router.get("/questions")
async def list_security_questions():
    """Return the available security questions used for account recovery."""
    return [{"id": key, "question_text": text} for key, text in QUESTIONS.items()]


@router.post("/setup", dependencies=[Depends(rate_limit(5))])
async def save_security_questions(
    payload: SecuritySetupRequest,
    current_user: dict = Depends(get_current_user),
):
    """Save or update the authenticated user's three recovery security questions.

    Updating existing answers requires verifying the user's current password.
    """
    user_id = str(current_user["_id"])
    if await get_answers(user_id) and not (
        payload.current_password
        and verify_password(payload.current_password, current_user["password"])
    ):
        raise HTTPException(400, "Enter your current password to change your answers")
    if any(item.question_id not in QUESTIONS for item in payload.answers):
        raise HTTPException(400, "Unknown security question")

    await mongodb.database["security_answers"].update_one(
        {"_id": user_id},
        {
            "$set": {
                "answers": [
                    {
                        "question_id": item.question_id,
                        "answer_hash": hash_password(item.answer),
                    }
                    for item in payload.answers
                ]
            }
        },
        upsert=True,
    )
    return {"message": "Security questions saved"}
