from fastapi import APIRouter, HTTPException, status
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import database
from app.schemas.user import UserLogin, UserRegister, UserResponse
from app.utils.security import (
    create_access_token,
    hash_password,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])
users_collection = database["users"]
BEARER_SCHEME = "bearer"


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserResponse,
)
async def register_user(user: UserRegister):
    email = str(user.email)
    existing_user = await users_collection.find_one(
        {
            "$or": [
                {"email": email},
                {"username": user.username},
            ]
        }
    )
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username already exists",
        )

    user_document = {
        "username": user.username,
        "email": email,
        "password": hash_password(user.password),
    }
    try:
        result = await users_collection.insert_one(user_document)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username already exists",
        ) from None

    return UserResponse(
        id=str(result.inserted_id),
        username=user.username,
        email=email,
    )


@router.post("/login")
async def login_user(user: UserLogin):
    account = await users_collection.find_one({"email": str(user.email)})
    if account is None or not verify_password(
        user.password,
        account["password"],
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {
        "access_token": create_access_token(str(account["_id"])),
        "token_type": BEARER_SCHEME,
    }
