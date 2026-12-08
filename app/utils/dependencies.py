from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import InvalidTokenError

from app.database.mongodb import database
from app.utils.security import decode_access_token

security = HTTPBearer()
optional_security = HTTPBearer(auto_error=False)


async def _resolve_user_from_token(token: str) -> dict[str, Any]:
    try:
        payload = decode_access_token(token)
        user_id = payload.get("sub")
        if not user_id:
            raise InvalidTokenError("Missing subject")
        object_id = ObjectId(user_id)
    except (InvalidTokenError, InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    user = await database["users"].find_one({"_id": object_id})
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict[str, Any]:
    return await _resolve_user_from_token(credentials.credentials)


async def get_current_user_flexible(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_security),
    token: str | None = Query(default=None),
) -> dict[str, Any]:
    raw_token = credentials.credentials if credentials else token
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await _resolve_user_from_token(raw_token)
