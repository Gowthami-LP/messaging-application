from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.services import message_service


class FakeMessagesCollection:
    def __init__(self):
        self.document = None
        self.inserted_id = None

    async def insert_one(self, document):
        self.document = document.copy()
        self.inserted_id = ObjectId()
        return SimpleNamespace(inserted_id=self.inserted_id)


@pytest.mark.asyncio
async def test_create_message_persists_reply_and_forward_references(monkeypatch):
    collection = FakeMessagesCollection()
    monkeypatch.setattr(message_service, "messages_collection", collection)
    reply_id = str(ObjectId())
    forwarded_id = str(ObjectId())

    message = await message_service.create_message(
        sender_id=str(ObjectId()),
        receiver_id=str(ObjectId()),
        content="hello",
        reply_to=reply_id,
        forwarded_from=forwarded_id,
    )

    assert message["_id"] == collection.inserted_id
    assert message["reply_to"] == reply_id
    assert message["forwarded_from"] == forwarded_id
    assert message["delivery_status"] == "sent"
    assert message["edited"] is False
    assert collection.document["conversation_type"] == "direct"


@pytest.mark.asyncio
async def test_create_group_message_has_explicit_group_conversation(monkeypatch):
    collection = FakeMessagesCollection()
    monkeypatch.setattr(message_service, "messages_collection", collection)
    group_id = str(ObjectId())

    message = await message_service.create_message(
        sender_id=str(ObjectId()),
        receiver_id=group_id,
        content="group only",
        group_id=group_id,
    )

    assert message["conversation_type"] == "group"
    assert message["conversation_id"] == group_id
    assert message["group_id"] == group_id
