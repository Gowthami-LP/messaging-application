from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.routes import conversations
from app.schemas.conversation import ConversationCreate


class FakeUsersCollection:
    def __init__(self, user_ids: set[ObjectId]):
        self.user_ids = user_ids

    async def find_one(self, query):
        user_id = query["_id"]
        if user_id in self.user_ids:
            return {"_id": user_id}
        return None


class FakeConversationsCollection:
    def __init__(self):
        self.documents = []
        self.last_update = None

    async def find_one(self, query):
        for document in self.documents:
            for condition in query.get("$or", [query]):
                participant_key = condition.get("participant_key")
                if participant_key == document.get("participant_key"):
                    return document

                participants = condition.get("participants")
                if participants and (
                    set(participants["$all"]) == set(document["participants"])
                    and len(document["participants"]) == participants["$size"]
                ):
                    return document
        return None

    async def insert_one(self, document):
        saved_document = {**document, "_id": ObjectId()}
        self.documents.append(saved_document)
        return SimpleNamespace(inserted_id=saved_document["_id"])

    async def update_one(self, query, update):
        self.last_update = (query, update)
        return SimpleNamespace(matched_count=1)


@pytest.mark.asyncio
async def test_create_conversation_returns_existing_id_for_same_users(monkeypatch):
    current_user_id = ObjectId()
    other_user_id = ObjectId()
    conversations_collection = FakeConversationsCollection()
    monkeypatch.setattr(
        conversations,
        "conversations_collection",
        conversations_collection,
    )
    monkeypatch.setattr(
        conversations,
        "users_collection",
        FakeUsersCollection({other_user_id}),
    )

    first = await conversations.create_conversation(
        ConversationCreate(other_user_id=str(other_user_id)),
        {"_id": current_user_id},
    )
    second = await conversations.create_conversation(
        ConversationCreate(other_user_id=str(other_user_id)),
        {"_id": current_user_id},
    )

    assert first.created is True
    assert second.created is False
    assert first.conversation_id == second.conversation_id
    assert conversations_collection.documents[0]["read_state"] == {
        str(current_user_id): {
            "unread": False,
            "last_read_at": conversations_collection.documents[0]["created_at"],
        },
        str(other_user_id): {
            "unread": False,
            "last_read_at": conversations_collection.documents[0]["created_at"],
        },
    }


@pytest.mark.asyncio
async def test_mark_unread_updates_only_the_requesting_participant(monkeypatch):
    current_user_id = ObjectId()
    conversation_id = ObjectId()
    collection = FakeConversationsCollection()
    monkeypatch.setattr(conversations, "conversations_collection", collection)

    result = await conversations.mark_unread(
        str(conversation_id),
        {"_id": current_user_id},
    )

    assert result == {"message": "Conversation marked as unread"}
    assert collection.last_update == (
        {
            "_id": conversation_id,
            "participants": str(current_user_id),
        },
        {"$set": {f"read_state.{current_user_id}.unread": True}},
    )
