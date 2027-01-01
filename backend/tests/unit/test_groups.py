from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.routes import groups


@pytest.mark.asyncio
async def test_get_member_group_rejects_malformed_id():
    with pytest.raises(HTTPException) as error:
        await groups.get_member_group("not-an-object-id", "user-1")

    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_get_member_group_hides_groups_from_nonmembers(monkeypatch):
    collection = SimpleNamespace(find_one=AsyncMock(return_value=None))
    monkeypatch.setattr(groups, "groups_collection", collection)

    with pytest.raises(HTTPException) as error:
        await groups.get_member_group(str(ObjectId()), "user-1")

    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_get_admin_group_denies_regular_member(monkeypatch):
    group = {"members": ["user-1", "user-2"], "owner_id": "user-1"}

    async def get_member_group(group_id, user_id):
        return group

    monkeypatch.setattr(groups, "get_member_group", get_member_group)

    with pytest.raises(HTTPException) as error:
        await groups.get_admin_group(str(ObjectId()), "user-2")

    assert error.value.status_code == 403


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    async def to_list(self, length=100):
        return self.documents[:length]


@pytest.mark.asyncio
async def test_create_group_deduplicates_members_and_notifies_them(monkeypatch):
    owner_id = str(ObjectId())
    member_id = str(ObjectId())
    group_id = ObjectId()
    users = SimpleNamespace(
        find=lambda query: FakeCursor(
            [{"_id": ObjectId(owner_id)}, {"_id": ObjectId(member_id)}]
        )
    )
    groups_collection = SimpleNamespace(
        insert_one=AsyncMock(return_value=SimpleNamespace(inserted_id=group_id))
    )
    manager = SimpleNamespace(send_personal_message=AsyncMock())
    monkeypatch.setattr(groups, "users_collection", users)
    monkeypatch.setattr(groups, "groups_collection", groups_collection)
    monkeypatch.setattr(groups, "manager", manager)

    result = await groups.create_group(
        groups.GroupCreate(
            name="  Team Chat ",
            member_ids=[member_id, member_id],
        ),
        {"_id": ObjectId(owner_id)},
    )

    document = groups_collection.insert_one.await_args.args[0]
    assert result["group_id"] == str(group_id)
    assert result["name"] == "Team Chat"
    assert result["members"] == [owner_id, member_id]
    assert result["admins"] == [owner_id]
    assert set(document["joined_after_seq"]) == {owner_id, member_id}
    manager.send_personal_message.assert_awaited_once_with(
        member_id,
        {"type": "group_updated", "group_id": str(group_id)},
    )


@pytest.mark.asyncio
async def test_create_group_rejects_unknown_members(monkeypatch):
    users = SimpleNamespace(find=lambda query: FakeCursor([]))
    monkeypatch.setattr(groups, "users_collection", users)

    with pytest.raises(HTTPException) as error:
        await groups.create_group(
            groups.GroupCreate(name="Team", member_ids=[str(ObjectId())]),
            {"_id": ObjectId()},
        )

    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_update_group_trims_name_and_promotes_only_members(monkeypatch):
    group_id = str(ObjectId())
    owner_id = str(ObjectId())
    member_id = str(ObjectId())
    group = {
        "_id": ObjectId(group_id),
        "name": "Old name",
        "members": [owner_id, member_id],
        "owner_id": owner_id,
        "admins": [owner_id],
        "description": "",
        "created_at": datetime.now(UTC),
    }
    update_one = AsyncMock()
    collection = SimpleNamespace(
        update_one=update_one,
        find_one=AsyncMock(return_value=group),
    )
    broadcast = AsyncMock()

    async def get_admin_group(requested_group_id, user_id):
        assert requested_group_id == group_id
        assert user_id == owner_id
        return group

    monkeypatch.setattr(groups, "get_admin_group", get_admin_group)
    monkeypatch.setattr(groups, "groups_collection", collection)
    monkeypatch.setattr(groups, "broadcast_group", broadcast)

    result = await groups.update_group(
        group_id,
        groups.GroupUpdate(
            name="  New name ",
            description="Project team",
            admin_ids=[owner_id, member_id, owner_id],
        ),
        {"_id": ObjectId(owner_id)},
    )

    update = update_one.await_args.args[1]["$set"]
    assert update == {
        "name": "New name",
        "description": "Project team",
        "admins": [owner_id, member_id],
    }
    assert result["group_id"] == group_id
    broadcast.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_group_rejects_admins_outside_group(monkeypatch):
    owner_id = str(ObjectId())
    outsider_id = str(ObjectId())
    group_id = str(ObjectId())
    group = {"members": [owner_id], "owner_id": owner_id}
    collection = SimpleNamespace(update_one=AsyncMock())

    async def get_admin_group(requested_group_id, user_id):
        return group

    monkeypatch.setattr(groups, "get_admin_group", get_admin_group)
    monkeypatch.setattr(groups, "groups_collection", collection)

    with pytest.raises(HTTPException) as error:
        await groups.update_group(
            group_id,
            groups.GroupUpdate(admin_ids=[owner_id, outsider_id]),
            {"_id": ObjectId(owner_id)},
        )

    assert error.value.status_code == 400
    collection.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_group_message_increments_sequence_and_tracks_delivery(
    monkeypatch,
):
    group_id = str(ObjectId())
    sender_id = str(ObjectId())
    member_id = str(ObjectId())
    message_id = ObjectId()
    group = {
        "_id": ObjectId(group_id),
        "members": [sender_id, member_id],
        "message_sequence": 1,
    }
    message = {
        "_id": message_id,
        "conversation_id": group_id,
        "conversation_type": "group",
        "group_id": group_id,
        "sender_id": sender_id,
        "receiver_id": group_id,
        "content": "Hello group",
        "created_at": datetime.now(UTC),
    }
    find_one_and_update = AsyncMock(return_value=group)
    groups_collection = SimpleNamespace(find_one_and_update=find_one_and_update)
    messages_collection = SimpleNamespace(update_one=AsyncMock())
    manager = SimpleNamespace(send_personal_message=AsyncMock(return_value=True))
    create_message = AsyncMock(return_value=message)
    monkeypatch.setattr(groups, "get_member_group", AsyncMock(return_value=group))
    monkeypatch.setattr(groups, "groups_collection", groups_collection)
    monkeypatch.setattr(groups, "messages_collection", messages_collection)
    monkeypatch.setattr(groups, "manager", manager)
    monkeypatch.setattr(groups, "create_message", create_message)

    result = await groups.send_group_message(
        group_id,
        groups.GroupMessageCreate(content="  Hello group  "),
        {"_id": ObjectId(sender_id), "username": "Alice"},
    )

    assert find_one_and_update.await_args.args[1] == {"$inc": {"message_sequence": 1}}
    assert create_message.await_args.args == (
        sender_id,
        group_id,
        "Hello group",
    )
    assert create_message.await_args.kwargs == {
        "group_id": group_id,
        "message_sequence": 1,
    }
    assert result["content"] == "Hello group"
    assert result["sender_name"] == "Alice"
    assert result["unread_by_me"] is False
    assert manager.send_personal_message.await_count == 3


@pytest.mark.asyncio
async def test_send_group_message_rejects_whitespace_only_content(monkeypatch):
    user_id = str(ObjectId())
    group_id = str(ObjectId())
    group_lookup = AsyncMock(return_value={"members": [user_id]})
    monkeypatch.setattr(groups, "get_member_group", group_lookup)
    find_one_and_update = AsyncMock()
    monkeypatch.setattr(
        groups,
        "groups_collection",
        SimpleNamespace(find_one_and_update=find_one_and_update),
    )

    with pytest.raises(HTTPException) as error:
        await groups.send_group_message(
            group_id,
            groups.GroupMessageCreate(content="   "),
            {"_id": ObjectId(user_id), "username": "Alice"},
        )

    assert error.value.status_code == 422
    find_one_and_update.assert_not_awaited()
