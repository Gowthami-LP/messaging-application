from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

from app.database.mongodb import database
from app.services.message_service import (
    active_expiry_filter,
    create_message,
    serialize_message_payload,
)
from app.utils.dependencies import get_current_user
from app.websocket.connection_manager import manager

router = APIRouter(prefix="/groups", tags=["Groups"])
groups_collection = database["groups"]
messages_collection = database["messages"]
users_collection = database["users"]


class GroupCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    member_ids: list[str] = Field(min_length=1, max_length=100)


class GroupMessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


class GroupMembersAdd(BaseModel):
    user_ids: list[str] = Field(min_length=1, max_length=100)


class GroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    admin_ids: list[str] | None = None


async def get_member_group(group_id: str, user_id: str) -> dict:
    if not ObjectId.is_valid(group_id):
        raise HTTPException(status_code=400, detail="Invalid group ID")

    group = await groups_collection.find_one(
        {"_id": ObjectId(group_id), "members": user_id}
    )

    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")

    return group


async def get_admin_group(group_id: str, user_id: str) -> dict:
    group = await get_member_group(group_id, user_id)

    if user_id not in (group.get("admins") or [group.get("owner_id")]):
        raise HTTPException(
            status_code=403,
            detail="Group administrator permission required",
        )

    return group


async def broadcast_group(
    group_id: str,
    event: dict,
    *,
    exclude_user: str | None = None,
) -> None:
    group = await groups_collection.find_one(
        {"_id": ObjectId(group_id)},
        {"members": 1},
    )

    if group:
        for member_id in group.get("members", []):
            if member_id != exclude_user:
                await manager.send_personal_message(member_id, event)


@router.post("")
async def create_group(
    payload: GroupCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a new group chat with the authenticated user as owner and admin."""
    name = payload.name.strip()

    if len(name) < 2:
        raise HTTPException(
            status_code=422,
            detail="Group name must be at least 2 characters",
        )

    owner_id = str(current_user["_id"])
    member_ids = list(dict.fromkeys([owner_id, *payload.member_ids]))

    if any(not ObjectId.is_valid(item) for item in member_ids):
        raise HTTPException(
            status_code=400,
            detail="One or more member IDs are invalid",
        )

    users = await users_collection.find(
        {"_id": {"$in": [ObjectId(item) for item in member_ids]}}
    ).to_list(length=101)

    if len(users) != len(member_ids):
        raise HTTPException(
            status_code=404,
            detail="One or more group members were not found",
        )

    document = {
        "name": name,
        "members": member_ids,
        "owner_id": owner_id,
        "admins": [owner_id],
        "description": "",
        "joined_at": {member_id: datetime.now(UTC) for member_id in member_ids},
        "message_sequence": 0,
        "joined_after_seq": {member_id: 0 for member_id in member_ids},
        "created_at": datetime.now(UTC),
    }

    result = await groups_collection.insert_one(document)
    document["_id"] = result.inserted_id

    for member_id in member_ids:
        if member_id != owner_id:
            await manager.send_personal_message(
                member_id,
                {
                    "type": "group_updated",
                    "group_id": str(result.inserted_id),
                },
            )

    return _group_response(document)


@router.get("")
async def list_groups(current_user: dict = Depends(get_current_user)):
    """List groups the authenticated user belongs to with last message and unread count."""
    user_id = str(current_user["_id"])

    groups = (
        await groups_collection.find({"members": user_id})
        .sort([("created_at", -1)])
        .to_list(length=100)
    )

    results = []

    for group in groups:
        joined_at = group.get("joined_at", {}).get(user_id)
        joined_sequence = group.get("joined_after_seq", {}).get(user_id)

        visibility = (
            {"message_sequence": {"$gt": joined_sequence}}
            if joined_sequence is not None
            else {"created_at": {"$gte": joined_at}}
            if joined_at
            else {}
        )

        last = await messages_collection.find_one(
            {
                "conversation_id": str(group["_id"]),
                "conversation_type": "group",
                "group_id": str(group["_id"]),
                **visibility,
                "is_deleted_for_everyone": {"$ne": True},
                **active_expiry_filter(),
            },
            sort=[("created_at", -1)],
        )

        item = _group_response(group)

        item["last_message"] = (
            {
                "content": last["content"],
                "created_at": last["created_at"],
            }
            if last
            else None
        )

        unread_filter = {
            "conversation_id": str(group["_id"]),
            "conversation_type": "group",
            "group_id": str(group["_id"]),
            "sender_id": {"$ne": user_id},
            "unread_by": user_id,
            "is_deleted_for_everyone": {"$ne": True},
            **active_expiry_filter(),
        }

        if joined_at:
            if joined_sequence is not None:
                unread_filter["message_sequence"] = {"$gt": joined_sequence}
            else:
                unread_filter["created_at"] = {"$gte": joined_at}

        item["unread_count"] = await messages_collection.count_documents(unread_filter)

        results.append(item)

    return results


@router.post("/{group_id}/members")
async def add_group_members(
    group_id: str,
    payload: GroupMembersAdd,
    current_user: dict = Depends(get_current_user),
):
    """Add one or more users to a group (admin only) and notify participants."""
    user_id = str(current_user["_id"])
    group = await get_admin_group(group_id, user_id)

    user_ids = list(dict.fromkeys(payload.user_ids))

    if any(not ObjectId.is_valid(user_id) for user_id in user_ids):
        raise HTTPException(
            status_code=400,
            detail="One or more member IDs are invalid",
        )

    existing = set(group.get("members", []))
    new_ids = [user_id for user_id in user_ids if user_id not in existing]

    if not new_ids:
        return {
            **_group_response(group),
            "added_member_ids": [],
        }

    found = await users_collection.find(
        {"_id": {"$in": [ObjectId(user_id) for user_id in new_ids]}}
    ).to_list(length=100)

    if len(found) != len(new_ids):
        raise HTTPException(
            status_code=404,
            detail="One or more users were not found",
        )

    joined_at = datetime.now(UTC)

    pipeline = [
        {
            "$set": {
                "members": {
                    "$setUnion": [
                        {"$ifNull": ["$members", []]},
                        new_ids,
                    ]
                },
                **{f"joined_at.{member_id}": joined_at for member_id in new_ids},
                **{
                    f"joined_after_seq.{member_id}": {
                        "$ifNull": ["$message_sequence", 0]
                    }
                    for member_id in new_ids
                },
            }
        }
    ]

    await groups_collection.update_one(
        {"_id": ObjectId(group_id)},
        pipeline,
    )

    updated = await groups_collection.find_one({"_id": ObjectId(group_id)})

    event = {
        "type": "group_updated",
        **_group_response(updated),
    }

    for member_id in new_ids:
        await manager.send_personal_message(
            member_id,
            {
                "type": "group_added",
                **_group_response(updated),
            },
        )

    await broadcast_group(group_id, event)

    return {
        **_group_response(updated),
        "added_member_ids": new_ids,
    }


@router.get("/{group_id}")
async def get_group_details(
    group_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Return group metadata and member profiles with their roles (member only)."""
    group = await get_member_group(
        group_id,
        str(current_user["_id"]),
    )

    member_ids = group.get("members", [])

    users = await users_collection.find(
        {
            "_id": {
                "$in": [ObjectId(uid) for uid in member_ids if ObjectId.is_valid(uid)]
            }
        },
        {"password": 0},  # nosec B105
    ).to_list(length=100)

    response = _group_response(group)

    response["member_details"] = [
        {
            "id": str(user["_id"]),
            "username": user.get("username", "Member"),
            "email": user.get("email"),
            "avatar_url": user.get("avatar_url"),
            "role": ("admin" if str(user["_id"]) in response["admins"] else "member"),
        }
        for user in users
    ]

    return response


@router.patch("/{group_id}")
async def update_group(
    group_id: str,
    payload: GroupUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update a group's name, description, or admin list (admin only)."""
    user_id = str(current_user["_id"])
    group = await get_admin_group(group_id, user_id)

    updates = payload.model_dump(exclude_unset=True)

    if "name" in updates:
        if updates["name"] is None or len(updates["name"].strip()) < 2:
            raise HTTPException(
                status_code=422,
                detail="Group name must be at least 2 characters",
            )

        updates["name"] = updates["name"].strip()

    if "admin_ids" in updates:
        admins = list(dict.fromkeys(updates.pop("admin_ids") or []))

        if not admins or any(uid not in group.get("members", []) for uid in admins):
            raise HTTPException(
                status_code=400,
                detail="Administrators must be existing group members",
            )

        updates["admins"] = admins

    if updates:
        await groups_collection.update_one(
            {"_id": ObjectId(group_id)},
            {"$set": updates},
        )

    updated = await groups_collection.find_one({"_id": ObjectId(group_id)})

    await broadcast_group(
        group_id,
        {
            "type": "group_updated",
            **_group_response(updated),
        },
    )

    return _group_response(updated)


@router.delete("/{group_id}/members/{member_id}")
async def remove_group_member(
    group_id: str,
    member_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Remove a non-owner member from a group (admin only) and notify them."""
    user_id = str(current_user["_id"])
    group = await get_admin_group(group_id, user_id)

    if member_id not in group.get("members", []):
        raise HTTPException(
            status_code=404,
            detail="Group member not found",
        )

    if member_id == group.get("owner_id"):
        raise HTTPException(
            status_code=400,
            detail="Transfer ownership before removing the group owner",
        )

    await groups_collection.update_one(
        {"_id": ObjectId(group_id)},
        {
            "$pull": {
                "members": member_id,
                "admins": member_id,
            },
            "$unset": {
                f"joined_at.{member_id}": "",
            },
        },
    )

    await manager.send_personal_message(
        member_id,
        {
            "type": "group_removed",
            "group_id": group_id,
        },
    )

    await broadcast_group(
        group_id,
        {
            "type": "group_updated",
            **_group_response(
                await groups_collection.find_one({"_id": ObjectId(group_id)})
            ),
        },
    )

    return {"message": "Member removed"}


@router.post("/{group_id}/leave")
async def leave_group(
    group_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Remove the authenticated user from a group (owners must transfer ownership first)."""
    user_id = str(current_user["_id"])
    group = await get_member_group(group_id, user_id)

    if user_id == group.get("owner_id"):
        raise HTTPException(
            status_code=400,
            detail="Group owner must transfer ownership before leaving",
        )

    await groups_collection.update_one(
        {"_id": ObjectId(group_id)},
        {
            "$pull": {
                "members": user_id,
                "admins": user_id,
            },
            "$unset": {
                f"joined_at.{user_id}": "",
            },
        },
    )

    await broadcast_group(
        group_id,
        {
            "type": "group_updated",
            **_group_response(
                await groups_collection.find_one({"_id": ObjectId(group_id)})
            ),
        },
    )

    return {"message": "You left the group"}


@router.delete("/{group_id}")
async def delete_group(
    group_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Delete a group (admin only), soft-delete its messages, and notify all members."""
    group = await get_admin_group(
        group_id,
        str(current_user["_id"]),
    )

    member_ids = list(group.get("members", []))

    await groups_collection.delete_one({"_id": ObjectId(group_id)})

    await messages_collection.update_many(
        {"group_id": group_id},
        {"$set": {"is_deleted_for_everyone": True}},
    )

    for member_id in member_ids:
        await manager.send_personal_message(
            member_id,
            {
                "type": "group_deleted",
                "group_id": group_id,
            },
        )

    return {"message": "Group deleted"}


@router.get("/{group_id}/messages")
async def get_group_messages(
    group_id: str,
    limit: int = 100,
    current_user: dict = Depends(get_current_user),
):
    """Fetch recent messages visible to the authenticated member in a group."""
    user_id = str(current_user["_id"])
    group = await get_member_group(group_id, user_id)

    limit = max(1, min(limit, 100))

    joined_at = group.get("joined_at", {}).get(user_id)
    joined_sequence = group.get("joined_after_seq", {}).get(user_id)

    history_filter = (
        {"message_sequence": {"$gt": joined_sequence}}
        if joined_sequence is not None
        else {
            "$or": [
                {"created_at": {"$gte": joined_at}},
                {"created_at": {"$exists": False}},
            ]
        }
        if joined_at
        else None
    )

    message_filter = {
        "conversation_id": group_id,
        "conversation_type": "group",
        "group_id": group_id,
        "deleted_for": {"$ne": user_id},
        "is_deleted_for_everyone": {"$ne": True},
        **active_expiry_filter(),
    }

    # Preserve the existing expiry conditions and add the history condition.
    if history_filter is not None:
        message_filter.setdefault("$and", []).append(history_filter)

    messages = (
        await messages_collection.find(message_filter)
        .sort([("created_at", -1), ("_id", -1)])
        .limit(limit)
        .to_list(length=limit)
    )

    messages.reverse()

    sender_ids = [
        ObjectId(msg["sender_id"])
        for msg in messages
        if ObjectId.is_valid(msg["sender_id"])
    ]

    sender_docs = (
        await users_collection.find(
            {"_id": {"$in": list(set(sender_ids))}},
            {"username": 1},
        ).to_list(length=len(sender_ids) or 1)
        if sender_ids
        else []
    )

    sender_names = {
        str(doc["_id"]): doc.get("username", "Member") for doc in sender_docs
    }

    results = []

    for message in messages:
        item = serialize_message_payload(
            message,
            current_user_id=user_id,
        )
        item["group_id"] = group_id
        item["sender_name"] = sender_names.get(
            message["sender_id"],
            "Member",
        )
        results.append(item)

    return results


@router.post("/{group_id}/messages", status_code=201)
async def send_group_message(
    group_id: str,
    payload: GroupMessageCreate,
    current_user: dict = Depends(get_current_user),
):
    """Post a message to a group, track per-member delivery, and broadcast it live."""
    user_id = str(current_user["_id"])
    group = await get_member_group(group_id, user_id)

    content = payload.content.strip()

    if not content:
        raise HTTPException(
            status_code=422,
            detail="Message content cannot be empty",
        )

    group = await groups_collection.find_one_and_update(
        {
            "_id": ObjectId(group_id),
            "members": user_id,
        },
        {"$inc": {"message_sequence": 1}},
        return_document=ReturnDocument.AFTER,
    )

    if group is None:
        raise HTTPException(
            status_code=404,
            detail="Group not found",
        )

    message_sequence = group["message_sequence"]

    message = await create_message(
        user_id,
        group_id,
        content,
        group_id=group_id,
        message_sequence=message_sequence,
    )

    message["unread_by"] = [
        member_id for member_id in group["members"] if member_id != user_id
    ]

    delivery_by = {
        member_id: "sent" for member_id in group["members"] if member_id != user_id
    }
    delivery_by[user_id] = "read"

    await messages_collection.update_one(
        {"_id": message["_id"]},
        {
            "$set": {
                "unread_by": message["unread_by"],
                "delivery_by": delivery_by,
                "read_by": {},
            }
        },
    )

    result = serialize_message_payload(
        message,
        current_user_id=user_id,
    )

    result.update(
        {
            "group_id": group_id,
            "sender_name": current_user["username"],
        }
    )

    event = {
        "type": "group_message",
        **result,
    }

    for member_id in group["members"]:
        delivered = await manager.send_personal_message(
            member_id,
            event,
        )

        if delivered and member_id != user_id:
            await messages_collection.update_one(
                {"_id": message["_id"]},
                {
                    "$set": {
                        f"delivery_by.{member_id}": "delivered",
                        f"delivered_by.{member_id}": datetime.now(UTC),
                    }
                },
            )

            await manager.send_personal_message(
                user_id,
                {
                    "type": "group_delivery_update",
                    "group_id": group_id,
                    "recipient_id": member_id,
                    "message_id": str(message["_id"]),
                    "delivery_status": "delivered",
                },
            )

    return result


@router.post("/{group_id}/read")
async def mark_group_read(
    group_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Mark visible unread messages in a group as read for the authenticated member."""
    user_id = str(current_user["_id"])
    group = await get_member_group(group_id, user_id)

    joined_at = group.get("joined_at", {}).get(user_id)

    query = {
        "conversation_id": group_id,
        "conversation_type": "group",
        "group_id": group_id,
        "sender_id": {"$ne": user_id},
        "unread_by": user_id,
    }

    if joined_at:
        joined_sequence = group.get("joined_after_seq", {}).get(user_id)

        if joined_sequence is not None:
            query["message_sequence"] = {"$gt": joined_sequence}
        else:
            query["created_at"] = {"$gte": joined_at}

    targets = await messages_collection.find(
        query,
        {"_id": 1, "sender_id": 1},
    ).to_list(length=500)

    read_at_dt = datetime.now(UTC)

    result = await messages_collection.update_many(
        query,
        {
            "$pull": {"unread_by": user_id},
            "$set": {
                f"read_by.{user_id}": read_at_dt,
                f"delivery_by.{user_id}": "read",
            },
        },
    )

    by_sender: dict[str, list[str]] = {}

    for target in targets:
        by_sender.setdefault(
            target["sender_id"],
            [],
        ).append(str(target["_id"]))

    read_at = read_at_dt.isoformat()

    for sender_id, message_ids in by_sender.items():
        await manager.send_personal_message(
            sender_id,
            {
                "type": "group_read",
                "group_id": group_id,
                "reader_id": user_id,
                "message_ids": message_ids,
                "read_at": read_at,
            },
        )

    return {"updated": result.modified_count}


def _group_response(group: dict) -> dict:
    return {
        "group_id": str(group["_id"]),
        "name": group["name"],
        "members": group.get("members", []),
        "owner_id": group["owner_id"],
        "admins": group.get("admins") or [group.get("owner_id")],
        "description": group.get("description", ""),
        "member_count": len(group.get("members", [])),
        "created_at": group["created_at"],
    }
