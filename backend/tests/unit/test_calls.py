from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.routes import calls


@pytest.fixture
def call_dependencies(monkeypatch):
    sender_id = str(ObjectId())
    recipient_id = str(ObjectId())
    users = SimpleNamespace(find_one=AsyncMock())
    conversations = SimpleNamespace(find_one=AsyncMock())
    manager = SimpleNamespace(send_personal_message=AsyncMock(return_value=True))
    monkeypatch.setattr(calls, "users_collection", users)
    monkeypatch.setattr(calls, "conversations_collection", conversations)
    monkeypatch.setattr(calls, "manager", manager)
    return sender_id, recipient_id, users, conversations, manager


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", ["invalid-id", "sender"])
async def test_send_call_signal_rejects_invalid_or_self_recipient(
    call_dependencies, recipient
):
    sender_id, _, users, conversations, manager = call_dependencies
    payload = calls.CallSignal(
        to=sender_id if recipient == "sender" else recipient,
        type="call_offer",
    )

    with pytest.raises(HTTPException) as error:
        await calls.send_call_signal(payload, {"_id": ObjectId(sender_id)})

    assert error.value.status_code == 400
    users.find_one.assert_not_awaited()
    conversations.find_one.assert_not_awaited()
    manager.send_personal_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_call_signal_returns_404_for_missing_recipient(call_dependencies):
    sender_id, recipient_id, users, conversations, manager = call_dependencies
    users.find_one.return_value = None

    with pytest.raises(HTTPException) as error:
        await calls.send_call_signal(
            calls.CallSignal(to=recipient_id, type="call_offer"),
            {"_id": ObjectId(sender_id)},
        )

    assert error.value.status_code == 404
    conversations.find_one.assert_not_awaited()
    manager.send_personal_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_call_signal_requires_direct_conversation(call_dependencies):
    sender_id, recipient_id, users, conversations, manager = call_dependencies
    users.find_one.return_value = {"_id": ObjectId(recipient_id)}
    conversations.find_one.return_value = None

    with pytest.raises(HTTPException) as error:
        await calls.send_call_signal(
            calls.CallSignal(to=recipient_id, type="call_offer"),
            {"_id": ObjectId(sender_id)},
        )

    assert error.value.status_code == 403
    manager.send_personal_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recipient_blocks", "sender_blocks"),
    [(["sender"], []), ([], ["recipient"])],
)
async def test_send_call_signal_rejects_blocked_call(
    call_dependencies, recipient_blocks, sender_blocks
):
    sender_id, recipient_id, users, conversations, manager = call_dependencies
    recipient = {"_id": ObjectId(recipient_id), "blocked_users": []}
    sender = {"blocked_users": []}
    if recipient_blocks:
        recipient["blocked_users"] = [sender_id]
    if sender_blocks:
        sender["blocked_users"] = [recipient_id]
    users.find_one.side_effect = [recipient, sender]
    conversations.find_one.return_value = {"_id": ObjectId()}

    with pytest.raises(HTTPException) as error:
        await calls.send_call_signal(
            calls.CallSignal(to=recipient_id, type="call_offer"),
            {"_id": ObjectId(sender_id)},
        )

    assert error.value.status_code == 403
    manager.send_personal_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_call_signal_returns_conflict_when_recipient_is_offline(
    call_dependencies,
):
    sender_id, recipient_id, users, conversations, manager = call_dependencies
    users.find_one.side_effect = [
        {"_id": ObjectId(recipient_id)},
        {"blocked_users": []},
    ]
    conversations.find_one.return_value = {"_id": ObjectId()}
    manager.send_personal_message.return_value = False

    with pytest.raises(HTTPException) as error:
        await calls.send_call_signal(
            calls.CallSignal(to=recipient_id, type="call_end"),
            {"_id": ObjectId(sender_id)},
        )

    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_send_call_signal_relays_signal_to_recipient(call_dependencies):
    sender_id, recipient_id, users, conversations, manager = call_dependencies
    users.find_one.side_effect = [
        {"_id": ObjectId(recipient_id)},
        {"blocked_users": []},
    ]
    conversations.find_one.return_value = {"_id": ObjectId()}
    payload = calls.CallSignal(
        to=recipient_id,
        type="call_offer",
        offer={"sdp": "offer-data"},
    )

    result = await calls.send_call_signal(payload, {"_id": ObjectId(sender_id)})

    assert result == {"sent": True, "to": recipient_id, "type": "call_offer"}
    manager.send_personal_message.assert_awaited_once_with(
        recipient_id,
        {
            "to": recipient_id,
            "type": "call_offer",
            "offer": {"sdp": "offer-data"},
            "from": sender_id,
        },
    )
