import re
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse

from app.config.settings import settings
from app.database.mongodb import database
from app.routes.groups import broadcast_group
from app.schemas.message import MessageCreate, MessageResponse, MessageUpdate
from app.services.concurrency_service import concurrency_manager
from app.services.message_service import (
    active_expiry_filter,
    create_message,
    delete_message_for_everyone,
    delete_message_for_me,
    deliver_message_realtime,
    edit_message,
    get_or_create_direct_conversation,
    mark_messages_read,
    purge_expired_messages,
    resolve_disappearing_expiry,
    serialize_message_payload,
)
from app.services.worker_tasks import (
    analyze_uploaded_file,
    build_chat_export_payload,
    score_search_results,
)
from app.utils.dependencies import get_current_user, get_current_user_flexible
from app.utils.logging_config import get_logger
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/messages", tags=["Messages"])
logger = get_logger("messages")
messages_collection = database["messages"]
users_collection = database["users"]
starred_messages_collection = database["starred_messages"]
pinned_messages_collection = database["pinned_messages"]
conversations_collection = database["conversations"]

ALLOWED_MEDIA_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".mp4",
    ".webm",
    ".mov",
    ".pdf",
    ".txt",
    ".csv",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".zip",
}

ALLOWED_VOICE_EXTENSIONS = {
    ".webm",
    ".ogg",
    ".mp3",
    ".wav",
    ".m4a",
    ".aac",
    ".mp4",
}


def _classify_media_category(content_type: str, extension: str) -> str:
    if content_type.startswith("image/") or extension in {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
    }:
        return "image"
    if content_type.startswith("video/") or extension in {".mp4", ".webm", ".mov"}:
        return "video"
    return "document"


async def _validate_receiver(
    receiver_id: str, sender_id: str | None = None
) -> dict[str, Any]:
    if not ObjectId.is_valid(receiver_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid receiver ID",
        )
    recipient = await users_collection.find_one({"_id": ObjectId(receiver_id)})
    if recipient is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Receiver not found",
        )
    if sender_id and (sender_id in recipient.get("blocked_users", [])):
        raise HTTPException(status_code=403, detail="You cannot message this user")
    if sender_id:
        sender = await users_collection.find_one(
            {"_id": ObjectId(sender_id)}, {"blocked_users": 1}
        )
        if receiver_id in (sender or {}).get("blocked_users", []):
            raise HTTPException(
                status_code=403, detail="Unblock this user before messaging"
            )
    return recipient


async def _validate_upload(
    file: UploadFile,
    allowed_extensions: set[str],
) -> tuple[bytes, str, str]:
    original_name = Path(file.filename or "upload.bin").name
    extension = Path(original_name).suffix.lower()
    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {extension or 'unknown'}",
        )
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )
    if len(file_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds {settings.MAX_FILE_SIZE_MB} MB limit",
        )
    content_type = file.content_type or "application/octet-stream"
    return file_bytes, original_name, content_type


async def _get_star_and_pin_sets(
    user_id: str,
    message_ids: list[str],
) -> tuple[set[str], set[str]]:
    if not message_ids:
        return set(), set()
    starred_docs = await starred_messages_collection.find(
        {"user_id": user_id, "message_id": {"$in": message_ids}}
    ).to_list(length=len(message_ids))
    pinned_docs = await pinned_messages_collection.find(
        {"message_id": {"$in": message_ids}}
    ).to_list(length=len(message_ids))
    return (
        {doc["message_id"] for doc in starred_docs},
        {doc["message_id"] for doc in pinned_docs},
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=MessageResponse)
async def send_direct_message(
    payload: MessageCreate,
    current_user: dict = Depends(get_current_user),
):
    """Send a direct text message, enforcing block rules and disappearing settings."""
    sender_id = str(current_user["_id"])
    content = payload.content.strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Message content cannot be empty",
        )

    await _validate_receiver(payload.receiver_id, sender_id)
    conversation = await get_or_create_direct_conversation(
        sender_id, payload.receiver_id
    )
    expires_at = await resolve_disappearing_expiry(
        sender_id,
        payload.receiver_id,
        payload.expires_in_seconds,
    )
    message = await create_message(
        sender_id,
        payload.receiver_id,
        content,
        reply_to=payload.reply_to,
        expires_at=expires_at,
        conversation_id=str(conversation["_id"]),
    )
    await deliver_message_realtime(message)
    return _message_response(message, current_user_id=sender_id)


@router.post(
    "/media",
    status_code=status.HTTP_201_CREATED,
    response_model=MessageResponse,
)
async def share_media_or_document(
    receiver_id: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    content: Annotated[str, Form()] = "",
    reply_to: Annotated[str | None, Form()] = None,
    expires_in_seconds: Annotated[int | None, Form()] = None,
    current_user: dict = Depends(get_current_user),
):
    """Upload and send an image, video, or document attachment in a direct chat."""
    sender_id = str(current_user["_id"])
    await _validate_receiver(receiver_id, sender_id)
    conversation = await get_or_create_direct_conversation(sender_id, receiver_id)
    file_bytes, original_name, content_type = await _validate_upload(
        file,
        ALLOWED_MEDIA_EXTENSIONS,
    )
    extension = Path(original_name).suffix.lower()
    stored_filename = f"{uuid4().hex}{extension}"
    target_path = Path(settings.UPLOAD_DIR) / stored_filename

    analysis = await concurrency_manager.run_in_process_pool(
        analyze_uploaded_file,
        file_bytes,
        original_name,
        content_type,
        False,
    )
    try:
        await concurrency_manager.write_file_threaded(target_path, file_bytes)
    except OSError:
        logger.exception("Failed to write uploaded media file %s", stored_filename)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store uploaded file",
        ) from None

    category = _classify_media_category(content_type, extension)
    attachment: dict[str, Any] = {
        "stored_filename": stored_filename,
        "original_filename": original_name,
        "content_type": content_type,
        "size_bytes": analysis["size_bytes"],
        "sha256": analysis["sha256"],
        "category": category,
        "url": f"/messages/media/{stored_filename}",
        "worker_pid": analysis["worker_pid"],
    }
    if "width" in analysis and "height" in analysis:
        attachment["width"] = analysis["width"]
        attachment["height"] = analysis["height"]

    expires_at = await resolve_disappearing_expiry(
        sender_id,
        receiver_id,
        expires_in_seconds,
    )
    message_text = content.strip() or original_name
    message = await create_message(
        sender_id,
        receiver_id,
        message_text,
        message_type=category,
        reply_to=reply_to,
        attachment=attachment,
        expires_at=expires_at,
        conversation_id=str(conversation["_id"]),
    )
    await deliver_message_realtime(message)
    return _message_response(message, current_user_id=sender_id)


@router.post(
    "/voice",
    status_code=status.HTTP_201_CREATED,
    response_model=MessageResponse,
)
async def send_voice_message(
    receiver_id: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    duration_seconds: Annotated[float | None, Form()] = None,
    reply_to: Annotated[str | None, Form()] = None,
    expires_in_seconds: Annotated[int | None, Form()] = None,
    current_user: dict = Depends(get_current_user),
):
    """Upload a voice note, compute its waveform in a worker process, and send it."""
    sender_id = str(current_user["_id"])
    await _validate_receiver(receiver_id, sender_id)
    conversation = await get_or_create_direct_conversation(sender_id, receiver_id)
    file_bytes, original_name, content_type = await _validate_upload(
        file,
        ALLOWED_VOICE_EXTENSIONS,
    )
    extension = Path(original_name).suffix.lower()
    stored_filename = f"voice_{uuid4().hex}{extension}"
    target_path = Path(settings.UPLOAD_DIR) / stored_filename

    analysis = await concurrency_manager.run_in_process_pool(
        analyze_uploaded_file,
        file_bytes,
        original_name,
        content_type,
        True,
    )
    try:
        await concurrency_manager.write_file_threaded(target_path, file_bytes)
    except OSError:
        logger.exception("Failed to write uploaded media file %s", stored_filename)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store uploaded file",
        ) from None

    attachment: dict[str, Any] = {
        "stored_filename": stored_filename,
        "original_filename": original_name,
        "content_type": content_type,
        "size_bytes": analysis["size_bytes"],
        "sha256": analysis["sha256"],
        "category": "voice",
        "duration_seconds": duration_seconds,
        "waveform": analysis.get("waveform", []),
        "url": f"/messages/media/{stored_filename}",
        "worker_pid": analysis["worker_pid"],
    }
    expires_at = await resolve_disappearing_expiry(
        sender_id,
        receiver_id,
        expires_in_seconds,
    )
    label = (
        f"Voice message ({round(duration_seconds, 1)}s)"
        if duration_seconds is not None
        else "Voice message"
    )
    message = await create_message(
        sender_id,
        receiver_id,
        label,
        message_type="voice",
        reply_to=reply_to,
        attachment=attachment,
        expires_at=expires_at,
        conversation_id=str(conversation["_id"]),
    )
    await deliver_message_realtime(message)
    return _message_response(message, current_user_id=sender_id)


@router.get("/media/{stored_filename}")
async def download_media_attachment(
    stored_filename: str,
    current_user: dict = Depends(get_current_user_flexible),
):
    """Serve an uploaded attachment to an authorized participant of its conversation."""
    safe_name = Path(stored_filename).name
    if safe_name != stored_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid filename",
        )

    user_id = str(current_user["_id"])
    message = await messages_collection.find_one(
        {
            "attachment.stored_filename": safe_name,
            "conversation_type": "direct",
            "$or": [
                {"sender_id": user_id},
                {"receiver_id": user_id},
            ],
            "deleted_for": {"$ne": user_id},
            "is_deleted_for_everyone": {"$ne": True},
            **active_expiry_filter(),
        }
    )
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )

    # Keep the access check explicit as well as in the Mongo query. This makes
    # the authorization boundary clear and prevents a malformed query adapter
    # or future query change from exposing another conversation's attachment.
    if user_id not in {message.get("sender_id"), message.get("receiver_id")}:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )

    file_path = Path(settings.UPLOAD_DIR) / safe_name
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File no longer exists on server",
        )

    attachment = message.get("attachment") or {}
    return FileResponse(
        path=file_path,
        media_type=attachment.get("content_type", "application/octet-stream"),
        filename=attachment.get("original_filename", safe_name),
    )


@router.get("/search")
async def search_direct_messages(
    q: str = Query(min_length=1, max_length=100),
    other_user_id: str | None = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    """Search direct message history and rank matches by relevance in a worker process."""
    user_id = str(current_user["_id"])
    if other_user_id is not None:
        if not ObjectId.is_valid(other_user_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid user ID",
            )
        participant_filter: dict[str, Any] = {
            "$or": [
                {"sender_id": user_id, "receiver_id": other_user_id},
                {"sender_id": other_user_id, "receiver_id": user_id},
            ]
        }
    else:
        participant_filter = {
            "$or": [
                {"sender_id": user_id},
                {"receiver_id": user_id},
            ]
        }

    cursor = (
        messages_collection.find(
            {
                **participant_filter,
                "conversation_type": "direct",
                "group_id": {"$exists": False},
                "content": {
                    "$regex": re.escape(q),
                    "$options": "i",
                },
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
        )
        .sort([("created_at", -1)])
        .limit(50)
    )
    results = await cursor.to_list(length=50)
    payload = [
        {
            "id": str(message["_id"]),
            "content": message["content"],
            "sender_id": message["sender_id"],
            "receiver_id": message["receiver_id"],
            "message_type": message.get("message_type", "text"),
            "created_at": message["created_at"].isoformat(),
        }
        for message in results
    ]
    if not payload:
        return []
    ranked = await concurrency_manager.run_in_process_pool(
        score_search_results,
        payload,
        q,
    )
    return ranked["results"]


@router.get("/starred", response_model=list[MessageResponse])
async def list_starred_messages(current_user: dict = Depends(get_current_user)):
    """List direct messages starred by the authenticated user."""
    user_id = str(current_user["_id"])
    starred_docs = (
        await starred_messages_collection.find({"user_id": user_id})
        .sort([("created_at", -1)])
        .to_list(length=100)
    )
    object_ids = [
        ObjectId(doc["message_id"])
        for doc in starred_docs
        if ObjectId.is_valid(doc["message_id"])
    ]
    if not object_ids:
        return []

    messages = (
        await messages_collection.find(
            {
                "_id": {"$in": object_ids},
                "conversation_type": "direct",
                "$or": [{"sender_id": user_id}, {"receiver_id": user_id}],
                "group_id": {"$exists": False},
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
        )
        .sort([("created_at", -1)])
        .to_list(length=100)
    )
    msg_ids = [str(m["_id"]) for m in messages]
    starred_ids, pinned_ids = await _get_star_and_pin_sets(user_id, msg_ids)
    return [
        _message_response(
            message,
            current_user_id=user_id,
            starred_ids=starred_ids,
            pinned_ids=pinned_ids,
        )
        for message in messages
    ]


@router.get("/pinned", response_model=list[MessageResponse])
async def list_pinned_messages(
    other_user_id: str | None = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    """List pinned direct messages, optionally filtered to a single peer."""
    user_id = str(current_user["_id"])
    pinned_docs = (
        await pinned_messages_collection.find()
        .sort([("created_at", -1)])
        .to_list(length=100)
    )
    object_ids = [
        ObjectId(doc["message_id"])
        for doc in pinned_docs
        if ObjectId.is_valid(doc["message_id"])
    ]
    if not object_ids:
        return []

    if other_user_id is not None:
        if not ObjectId.is_valid(other_user_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid user ID",
            )
        participant_filter: dict[str, Any] = {
            "$or": [
                {"sender_id": user_id, "receiver_id": other_user_id},
                {"sender_id": other_user_id, "receiver_id": user_id},
            ]
        }
    else:
        participant_filter = {"$or": [{"sender_id": user_id}, {"receiver_id": user_id}]}

    messages = (
        await messages_collection.find(
            {
                "_id": {"$in": object_ids},
                "conversation_type": "direct",
                "group_id": {"$exists": False},
                **participant_filter,
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
        )
        .sort([("created_at", -1)])
        .to_list(length=100)
    )
    msg_ids = [str(m["_id"]) for m in messages]
    starred_ids, pinned_ids = await _get_star_and_pin_sets(user_id, msg_ids)
    return [
        _message_response(
            message,
            current_user_id=user_id,
            starred_ids=starred_ids,
            pinned_ids=pinned_ids,
        )
        for message in messages
    ]


@router.post("/read/{other_user_id}")
async def mark_chat_messages_read(
    other_user_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark all unread direct messages from the specified user as read."""
    if not ObjectId.is_valid(other_user_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID",
        )
    user_id = str(current_user["_id"])
    conversation = await conversations_collection.find_one(
        {
            "participants": {"$all": [user_id, other_user_id], "$size": 2},
            "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
        }
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    summary = await mark_messages_read(
        user_id, conversation_id=str(conversation["_id"])
    )
    return {"message": "Messages marked as read", **summary}


@router.post("/{message_id}/read")
async def mark_single_message_read(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark a single incoming direct message as read."""
    if not ObjectId.is_valid(message_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid message ID",
        )
    summary = await mark_messages_read(
        str(current_user["_id"]),
        message_id=message_id,
    )
    return {"message": "Message read status updated", **summary}


@router.delete("/expired/purge")
async def purge_expired_disappearing_messages(
    current_user: dict = Depends(get_current_user),
):
    """Immediately delete expired disappearing messages and their uploaded files."""
    purged = await purge_expired_messages()
    return {"purged_count": purged}


@router.patch("/{message_id}", response_model=MessageResponse)
async def edit_direct_message(
    message_id: str,
    payload: MessageUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit the content of a message sent by the authenticated user and notify peers."""
    content = payload.content.strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Message content cannot be empty",
        )

    user_id = str(current_user["_id"])
    message = await edit_message(
        message_id,
        user_id,
        content,
    )
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found or you are not its sender",
        )

    edit_event = {
        "type": "message_edited",
        "id": str(message["_id"]),
        "content": message["content"],
        "edited": True,
        "edited_at": (
            message["edited_at"].isoformat() if message.get("edited_at") else None
        ),
    }
    if message.get("group_id"):
        await broadcast_group(message["group_id"], edit_event, exclude_user=user_id)
    else:
        await manager.send_personal_message(message["receiver_id"], edit_event)
    return _message_response(message, current_user_id=user_id)


@router.delete("/{message_id}/me")
async def delete_message_for_current_user(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Hide a message from the authenticated user's view without affecting others."""
    deleted = await delete_message_for_me(
        message_id,
        str(current_user["_id"]),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found",
        )
    return {"detail": "Message deleted for you"}


@router.delete("/{message_id}/everyone")
async def delete_message_for_all_participants(
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Delete a message sent by the user for all participants and clear pins/stars."""
    user_id = str(current_user["_id"])
    existing = None
    if ObjectId.is_valid(message_id):
        existing = await messages_collection.find_one(
            {"_id": ObjectId(message_id), "sender_id": user_id}
        )

    deleted = await delete_message_for_everyone(
        message_id,
        user_id,
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found or you are not its sender",
        )

    await pinned_messages_collection.delete_many({"message_id": message_id})
    await starred_messages_collection.delete_many({"message_id": message_id})

    if existing:
        delete_event = {
            "type": "message_deleted",
            "id": message_id,
            "sender_id": user_id,
        }
        if existing.get("group_id"):
            await broadcast_group(
                existing["group_id"], delete_event, exclude_user=user_id
            )
        else:
            await manager.send_personal_message(existing["receiver_id"], delete_event)
    return {"detail": "Message deleted for everyone"}


@router.get("/{other_user_id}/export")
async def export_chat_history(
    other_user_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Generate a chat transcript and message stats export in a worker process."""
    try:
        ObjectId(other_user_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID",
        ) from None

    user_id = str(current_user["_id"])
    messages = (
        await messages_collection.find(
            {
                "conversation_type": "direct",
                "$or": [
                    {"sender_id": user_id, "receiver_id": other_user_id},
                    {"sender_id": other_user_id, "receiver_id": user_id},
                ],
                "group_id": {"$exists": False},
                "deleted_for": {"$ne": user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
        )
        .sort([("created_at", 1), ("_id", 1)])
        .to_list(length=500)
    )
    serializable = [
        {
            "id": str(msg["_id"]),
            "sender_id": msg["sender_id"],
            "receiver_id": msg["receiver_id"],
            "message_type": msg.get("message_type", "text"),
            "content": msg["content"],
            "created_at": msg["created_at"].isoformat(),
        }
        for msg in messages
    ]
    return await concurrency_manager.run_in_process_pool(
        build_chat_export_payload,
        serializable,
        other_user_id,
    )


async def _direct_history(
    conversation_id: str, current_user_id: str, limit: int
) -> list[MessageResponse]:
    conversation = await conversations_collection.find_one(
        {
            "_id": ObjectId(conversation_id),
            "participants": current_user_id,
            "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
        }
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    messages = (
        await messages_collection.find(
            {
                "conversation_id": conversation_id,
                "conversation_type": "direct",
                "group_id": {"$exists": False},
                "deleted_for": {"$ne": current_user_id},
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            }
        )
        .sort([("created_at", -1), ("_id", -1)])
        .limit(limit)
        .to_list(length=limit)
    )
    messages.reverse()
    msg_ids = [str(message["_id"]) for message in messages]
    starred_ids, pinned_ids = await _get_star_and_pin_sets(current_user_id, msg_ids)
    return [
        _message_response(
            message,
            current_user_id=current_user_id,
            starred_ids=starred_ids,
            pinned_ids=pinned_ids,
        )
        for message in messages
    ]


@router.get("/conversation/{conversation_id}", response_model=list[MessageResponse])
async def get_conversation_history(
    conversation_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    """Fetch recent visible messages for a direct conversation by conversation ID."""
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID")
    return await _direct_history(conversation_id, str(current_user["_id"]), limit)


@router.get("/{other_user_id}", response_model=list[MessageResponse])
async def get_direct_chat_history(
    other_user_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    """Fetch recent visible direct messages exchanged with the specified user."""
    try:
        ObjectId(other_user_id)
    except (InvalidId, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID",
        ) from None

    current_user_id = str(current_user["_id"])
    conversation = await conversations_collection.find_one(
        {
            "participants": {"$all": [current_user_id, other_user_id], "$size": 2},
            "$or": [{"type": "direct"}, {"type": {"$exists": False}}],
        }
    )
    if conversation is None:
        return []
    return await _direct_history(str(conversation["_id"]), current_user_id, limit)


def _message_response(
    message: dict,
    *,
    current_user_id: str | None = None,
    starred_ids: set[str] | None = None,
    pinned_ids: set[str] | None = None,
) -> MessageResponse:
    return MessageResponse(
        **serialize_message_payload(
            message,
            current_user_id=current_user_id,
            starred_ids=starred_ids,
            pinned_ids=pinned_ids,
        )
    )
