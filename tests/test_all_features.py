import copy
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo import ReturnDocument

from app import main as app_main
from app.config import settings as settings_mod
from app.database import mongodb as mongodb_mod
from app.routes import auth as auth_routes
from app.routes import chat as chat_routes
from app.routes import conversations as conv_routes
from app.routes import groups as groups_routes
from app.routes import health as health_routes
from app.routes import message_interactions as interactions_routes
from app.routes import messages as messages_routes
from app.routes import users as users_routes
from app.services import message_service
from app.utils import dependencies as deps_mod


def _get_nested(doc: dict, dotted_key: str):
    cur = doc
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_nested(doc: dict, dotted_key: str, value) -> None:
    parts = dotted_key.split(".")
    cur = doc
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _match_condition(value, cond) -> bool:
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        for op, target in cond.items():
            if op == "$ne":
                if isinstance(value, list):
                    if target in value:
                        return False
                elif value == target:
                    return False
            elif op == "$in":
                if isinstance(value, list):
                    if not any(v in target for v in value):
                        return False
                elif value not in target:
                    return False
            elif op == "$nin":
                if isinstance(value, list):
                    if any(v in target for v in value):
                        return False
                elif value in target:
                    return False
            elif op == "$gt":
                if value is None or not (value > target):
                    return False
            elif op == "$gte":
                if value is None or not (value >= target):
                    return False
            elif op == "$lte":
                if value is None or not (value <= target):
                    return False
            elif op == "$exists":
                exists = value is not None
                if exists != target:
                    return False
            elif op == "$regex":
                flags = re.IGNORECASE if "i" in cond.get("$options", "") else 0
                if not re.search(target, str(value or ""), flags):
                    return False
            elif op == "$options":
                continue
            elif op == "$all":
                if not isinstance(value, list) or not all(x in value for x in target):
                    return False
                if "$size" in cond and len(value) != cond["$size"]:
                    return False
            elif op == "$size" and (
                not isinstance(value, list) or len(value) != target
            ):
                return False
        return True

    if isinstance(value, list):
        return cond in value
    return value == cond


def _matches(doc: dict, query: dict) -> bool:
    if not query:
        return True
    for key, cond in query.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
        elif key == "$and":
            if not all(_matches(doc, sub) for sub in cond):
                return False
        else:
            val = _get_nested(doc, key) if "." in key else doc.get(key)
            if "$exists" in cond if isinstance(cond, dict) else False:
                has_key = key in doc if "." not in key else val is not None
                if cond["$exists"] != has_key:
                    return False
                rest = {k: v for k, v in cond.items() if k != "$exists"}
                if rest and not _match_condition(val, rest):
                    return False
            elif not _match_condition(val, cond):
                return False
    return True


class InMemoryCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs

    def sort(self, keys: list[tuple[str, int]]):
        for field, direction in reversed(keys):
            self._docs.sort(
                key=lambda d: (
                    d.get(field) is None,
                    d.get(field) or datetime.min.replace(tzinfo=UTC),
                ),
                reverse=(direction == -1),
            )
        return self

    def limit(self, count: int):
        self._docs = self._docs[:count]
        return self

    async def to_list(self, length: int = 100):
        return [copy.deepcopy(d) for d in self._docs[:length]]

    def __aiter__(self):
        self._async_iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return copy.deepcopy(next(self._async_iter))
        except StopIteration:
            raise StopAsyncIteration from None


class InMemoryCollection:
    def __init__(self):
        self.docs: list[dict] = []

    async def create_index(self, *args, **kwargs):
        return "ok"

    async def find_one(self, query: dict, projection: dict | None = None, sort=None):
        matching = [doc for doc in self.docs if _matches(doc, query)]
        if sort:
            for field, direction in reversed(sort):
                matching.sort(key=lambda doc: doc.get(field), reverse=direction == -1)
        for doc in matching:
            res = copy.deepcopy(doc)
            if projection:
                for k, v in projection.items():
                    if v == 0:
                        res.pop(k, None)
            return res
        return None

    def find(self, query: dict | None = None, projection: dict | None = None):
        matched = [copy.deepcopy(d) for d in self.docs if _matches(d, query or {})]
        if projection:
            for d in matched:
                for k, v in projection.items():
                    if v == 0:
                        d.pop(k, None)
        return InMemoryCursor(matched)

    async def insert_one(self, document: dict):
        doc = copy.deepcopy(document)
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)
        return SimpleNamespace(inserted_id=doc["_id"])

    def _apply_update(self, doc: dict, update: dict, is_insert: bool = False):
        if isinstance(update, list):
            for stage in update:
                for key, expression in stage.get("$set", {}).items():
                    if isinstance(expression, dict) and "$setUnion" in expression:
                        values = expression["$setUnion"][1]
                        existing = doc.get("members", [])
                        resolved = list(existing)
                        for value in values:
                            if value not in resolved:
                                resolved.append(value)
                    elif isinstance(expression, dict) and "$ifNull" in expression:
                        field = expression["$ifNull"][0].lstrip("$")
                        resolved = doc.get(field, expression["$ifNull"][1])
                    else:
                        resolved = expression
                    if "." in key:
                        _set_nested(doc, key, copy.deepcopy(resolved))
                    else:
                        doc[key] = copy.deepcopy(resolved)
            return
        if "$set" in update:
            for k, v in update["$set"].items():
                if "." in k:
                    _set_nested(doc, k, copy.deepcopy(v))
                else:
                    doc[k] = copy.deepcopy(v)
        if "$setOnInsert" in update and is_insert:
            for k, v in update["$setOnInsert"].items():
                doc[k] = copy.deepcopy(v)
        if "$inc" in update:
            for k, amount in update["$inc"].items():
                doc[k] = doc.get(k, 0) + amount
        if "$addToSet" in update:
            for k, v in update["$addToSet"].items():
                arr = doc.setdefault(k, [])
                values = (
                    v.get("$each", []) if isinstance(v, dict) and "$each" in v else [v]
                )
                for value in values:
                    if value not in arr:
                        arr.append(copy.deepcopy(value))
        if "$pull" in update:
            for k, v in update["$pull"].items():
                arr = doc.get(k, [])
                if isinstance(v, dict):
                    doc[k] = [
                        item
                        for item in arr
                        if not (
                            isinstance(item, dict)
                            and all(item.get(pk) == pv for pk, pv in v.items())
                        )
                    ]
                else:
                    doc[k] = [item for item in arr if item != v]

    async def update_one(self, query: dict, update: dict, upsert: bool = False):
        for doc in self.docs:
            if _matches(doc, query):
                self._apply_update(doc, update, is_insert=False)
                return SimpleNamespace(matched_count=1, modified_count=1)
        if upsert:
            new_doc = {"_id": ObjectId()}
            for k, v in query.items():
                if not k.startswith("$") and not isinstance(v, dict):
                    new_doc[k] = copy.deepcopy(v)
            self._apply_update(new_doc, update, is_insert=True)
            self.docs.append(new_doc)
            return SimpleNamespace(matched_count=0, modified_count=0)
        return SimpleNamespace(matched_count=0, modified_count=0)

    async def update_many(self, query: dict, update: dict):
        count = 0
        for doc in self.docs:
            if _matches(doc, query):
                self._apply_update(doc, update, is_insert=False)
                count += 1
        return SimpleNamespace(matched_count=count, modified_count=count)

    async def find_one_and_update(
        self,
        query: dict,
        update: dict,
        return_document=ReturnDocument.BEFORE,
    ):
        for doc in self.docs:
            if _matches(doc, query):
                before = copy.deepcopy(doc)
                self._apply_update(doc, update, is_insert=False)
                if return_document == ReturnDocument.AFTER:
                    return copy.deepcopy(doc)
                return before
        return None

    async def delete_one(self, query: dict):
        for idx, doc in enumerate(self.docs):
            if _matches(doc, query):
                self.docs.pop(idx)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query: dict):
        before = len(self.docs)
        self.docs = [doc for doc in self.docs if not _matches(doc, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    async def count_documents(self, query: dict):
        return sum(1 for doc in self.docs if _matches(doc, query))


class InMemoryDatabase:
    def __init__(self):
        self.collections = {
            "users": InMemoryCollection(),
            "messages": InMemoryCollection(),
            "conversations": InMemoryCollection(),
            "starred_messages": InMemoryCollection(),
            "pinned_messages": InMemoryCollection(),
        }

    def __getitem__(self, name: str):
        return self.collections.setdefault(name, InMemoryCollection())

    async def command(self, cmd: str):
        return {"ok": 1}


@pytest.fixture()
def test_client(monkeypatch, tmp_path: Path):
    db = InMemoryDatabase()

    async def fake_connect():
        return None

    async def fake_close():
        return None

    monkeypatch.setattr(settings_mod.settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(mongodb_mod, "database", db)
    monkeypatch.setattr(app_main, "connect_database", fake_connect)
    monkeypatch.setattr(app_main, "close_database", fake_close)
    monkeypatch.setattr(deps_mod, "database", db)
    monkeypatch.setattr(health_routes, "database", db)

    monkeypatch.setattr(auth_routes, "users_collection", db["users"])
    monkeypatch.setattr(users_routes, "users_collection", db["users"])
    monkeypatch.setattr(chat_routes, "users_collection", db["users"])
    monkeypatch.setattr(groups_routes, "groups_collection", db["groups"])
    monkeypatch.setattr(groups_routes, "messages_collection", db["messages"])
    monkeypatch.setattr(groups_routes, "users_collection", db["users"])

    monkeypatch.setattr(conv_routes, "conversations_collection", db["conversations"])
    monkeypatch.setattr(conv_routes, "users_collection", db["users"])
    monkeypatch.setattr(conv_routes, "messages_collection", db["messages"])

    monkeypatch.setattr(messages_routes, "messages_collection", db["messages"])
    monkeypatch.setattr(
        messages_routes, "conversations_collection", db["conversations"]
    )
    monkeypatch.setattr(messages_routes, "users_collection", db["users"])
    monkeypatch.setattr(
        messages_routes, "starred_messages_collection", db["starred_messages"]
    )
    monkeypatch.setattr(
        messages_routes, "pinned_messages_collection", db["pinned_messages"]
    )

    monkeypatch.setattr(interactions_routes, "messages_collection", db["messages"])
    monkeypatch.setattr(interactions_routes, "users_collection", db["users"])
    monkeypatch.setattr(
        interactions_routes, "conversations_collection", db["conversations"]
    )
    monkeypatch.setattr(
        interactions_routes, "starred_messages_collection", db["starred_messages"]
    )
    monkeypatch.setattr(
        interactions_routes, "pinned_messages_collection", db["pinned_messages"]
    )

    monkeypatch.setattr(message_service, "database", db)
    monkeypatch.setattr(message_service, "messages_collection", db["messages"])
    monkeypatch.setattr(
        message_service, "conversations_collection", db["conversations"]
    )
    monkeypatch.setattr(message_service, "users_collection", db["users"])

    with TestClient(app_main.app) as client:
        yield client, db


def _register_and_login(
    client: TestClient, username: str, email: str
) -> tuple[str, str]:
    reg = client.post(
        "/auth/register",
        json={"username": username, "email": email, "password": "Password123!"},
    )
    assert reg.status_code == 201
    user_id = reg.json()["id"]

    login = client.post(
        "/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    assert login.status_code == 200
    token = login.json()["access_token"]
    return user_id, token


def test_direct_and_group_histories_are_isolated(test_client, monkeypatch):
    client, db = test_client
    alice_id, alice_token = _register_and_login(
        client, "gowthami", "gowthami@example.com"
    )
    bob_id, bob_token = _register_and_login(client, "theju", "theju@example.com")
    charlie_id, charlie_token = _register_and_login(
        client, "jayasurya", "jayasurya@example.com"
    )
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}
    charlie_headers = {"Authorization": f"Bearer {charlie_token}"}

    direct = client.post(
        "/conversations", json={"other_user_id": bob_id}, headers=alice_headers
    )
    assert direct.status_code == 200
    direct_conversation_id = direct.json()["conversation_id"]
    assert (
        client.post(
            "/messages",
            json={"receiver_id": bob_id, "content": "direct only"},
            headers=alice_headers,
        ).status_code
        == 201
    )
    direct_doc = db["messages"].docs[-1]
    assert direct_doc["conversation_id"] == direct_conversation_id
    assert direct_doc["conversation_type"] == "direct"
    group = client.post(
        "/groups",
        json={"name": "Friends", "member_ids": [bob_id]},
        headers=alice_headers,
    )
    assert group.status_code == 200
    group_id = group.json()["group_id"]
    group_recipients = []
    send_personal = groups_routes.manager.send_personal_message

    async def capture_group_recipients(user_id, event):
        if event.get("type") == "group_message":
            group_recipients.append(user_id)
        return await send_personal(user_id, event)

    monkeypatch.setattr(
        groups_routes.manager, "send_personal_message", capture_group_recipients
    )
    assert (
        client.post(
            f"/groups/{group_id}/messages",
            json={"content": "group only"},
            headers=alice_headers,
        ).status_code
        == 201
    )
    assert set(group_recipients) == {alice_id, bob_id}
    assert charlie_id not in group_recipients
    group_doc = db["messages"].docs[-1]
    assert group_doc["conversation_id"] == group_id
    assert group_doc["conversation_type"] == "group"

    direct_history = client.get(f"/messages/{alice_id}", headers=bob_headers)
    group_history = client.get(f"/groups/{group_id}/messages", headers=bob_headers)
    assert [message["content"] for message in direct_history.json()] == ["direct only"]
    assert [message["content"] for message in group_history.json()] == ["group only"]
    direct_by_conversation = client.get(
        f"/messages/conversation/{direct_conversation_id}", headers=bob_headers
    )
    assert [message["content"] for message in direct_by_conversation.json()] == [
        "direct only"
    ]
    assert (
        client.get(
            f"/messages/conversation/{direct_conversation_id}", headers=charlie_headers
        ).status_code
        == 404
    )
    assert client.get("/conversations", headers=charlie_headers).json() == []
    assert (
        client.get(f"/groups/{group_id}/messages", headers=charlie_headers).status_code
        == 404
    )
    assert (
        client.post(
            f"/groups/{group_id}/members",
            json={"user_ids": [charlie_id]},
            headers=bob_headers,
        ).status_code
        == 403
    )
    add_member = client.post(
        f"/groups/{group_id}/members",
        json={"user_ids": [charlie_id]},
        headers=alice_headers,
    )
    assert add_member.status_code == 200
    assert charlie_id in db["groups"].docs[0]["members"]
    assert add_member.json()["member_count"] == 3
    assert [
        item["group_id"]
        for item in client.get("/groups", headers=charlie_headers).json()
    ] == [group_id]
    duplicate_add = client.post(
        f"/groups/{group_id}/members",
        json={"user_ids": [charlie_id]},
        headers=alice_headers,
    )
    assert duplicate_add.status_code == 200
    assert duplicate_add.json()["members"].count(charlie_id) == 1
    assert (
        client.get(f"/groups/{group_id}/messages", headers=charlie_headers).json() == []
    )
    assert (
        client.post(
            f"/groups/{group_id}/messages",
            json={"content": "after join"},
            headers=alice_headers,
        ).status_code
        == 201
    )
    assert charlie_id in group_recipients
    assert [
        message["content"]
        for message in client.get(
            f"/groups/{group_id}/messages", headers=charlie_headers
        ).json()
    ] == ["after join"]


def test_opening_direct_conversation_clears_only_that_users_unread_badge(test_client):
    client, _ = test_client
    _, alice_token = _register_and_login(client, "gowthami", "gowthami@example.com")
    bob_id, bob_token = _register_and_login(client, "theju", "theju@example.com")
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}

    conversation_id = client.post(
        "/conversations", json={"other_user_id": bob_id}, headers=alice_headers
    ).json()["conversation_id"]
    sent = client.post(
        "/messages",
        json={"receiver_id": bob_id, "content": "Hello Theju"},
        headers=alice_headers,
    )
    assert sent.status_code == 201
    assert (
        client.get("/conversations", headers=bob_headers).json()[0]["unread_count"] == 1
    )
    assert (
        client.get("/conversations", headers=alice_headers).json()[0]["unread_count"]
        == 0
    )

    read = client.post(f"/conversations/{conversation_id}/read", headers=bob_headers)
    assert read.status_code == 200
    bob_conversation = client.get("/conversations", headers=bob_headers).json()[0]
    alice_conversation = client.get("/conversations", headers=alice_headers).json()[0]
    assert bob_conversation["unread_count"] == 0
    assert bob_conversation["unread"] is False
    assert alice_conversation["unread_count"] == 0


@pytest.mark.asyncio
async def test_legacy_message_migration_assigns_direct_and_group_ids(test_client):
    _, db = test_client
    direct_message = {
        "sender_id": str(ObjectId()),
        "receiver_id": str(ObjectId()),
        "content": "legacy direct",
    }
    group_id = str(ObjectId())
    group_message = {
        "sender_id": str(ObjectId()),
        "receiver_id": group_id,
        "group_id": group_id,
        "content": "legacy group",
    }
    await db["messages"].insert_one(direct_message)
    await db["messages"].insert_one(group_message)

    migrated = await mongodb_mod.migrate_message_conversations()

    assert migrated == 2
    direct_stored, group_stored = db["messages"].docs[-2:]
    assert direct_stored["conversation_type"] == "direct"
    assert ObjectId.is_valid(direct_stored["conversation_id"])
    assert group_stored["conversation_id"] == group_id
    assert group_stored["conversation_type"] == "group"
    assert direct_stored["unread_by"] == [direct_message["receiver_id"]]


def test_all_18_features_and_concurrency(
    test_client: tuple[TestClient, InMemoryDatabase],
):
    client, db = test_client

    # Register three users: Alice, Bob, Charlie
    alice_id, alice_token = _register_and_login(client, "alice", "alice@example.com")
    bob_id, bob_token = _register_and_login(client, "bob", "bob@example.com")
    charlie_id, charlie_token = _register_and_login(
        client, "charlie", "charlie@example.com"
    )

    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}
    charlie_headers = {"Authorization": f"Bearer {charlie_token}"}

    # Frontend HTML/CSS/JS check
    ui_res = client.get("/ui/")
    assert ui_res.status_code == 200
    assert "PulseChat" in ui_res.text

    # Users directory
    users_res = client.get("/users", headers=alice_headers)
    assert users_res.status_code == 200
    assert len(users_res.json()) == 2

    # Create conversation
    conv_res = client.post(
        "/conversations",
        json={"other_user_id": bob_id},
        headers=alice_headers,
    )
    assert conv_res.status_code == 200
    conv_id = conv_res.json()["conversation_id"]

    # 1 & 2: Send message (REST) while Bob is offline -> delivery_status == "sent"
    sent_rest = client.post(
        "/messages",
        json={"receiver_id": bob_id, "content": "Hello Bob from REST!"},
        headers=alice_headers,
    )
    assert sent_rest.status_code == 201
    msg1_id = sent_rest.json()["id"]
    assert sent_rest.json()["delivery_status"] == "sent"

    # 18: Bob connects via WebSocket -> pending "sent" message becomes "delivered"
    with client.websocket_connect(f"/ws?token={bob_token}") as bob_ws:
        history_bob = client.get(f"/messages/{alice_id}", headers=bob_headers)
        assert history_bob.status_code == 200
        assert history_bob.json()[0]["delivery_status"] == "delivered"

        # 1 & 2: Alice connects via WebSocket, sends live message -> Bob receives it live
        with client.websocket_connect(f"/ws?token={alice_token}") as alice_ws:
            alice_ws.send_json(
                {"receiver_id": bob_id, "content": "Live WebSocket hello"}
            )
            bob_event = bob_ws.receive_json()
            while bob_event.get("type") == "presence":
                bob_event = bob_ws.receive_json()
            assert bob_event["type"] == "new_message"
            assert bob_event["content"] == "Live WebSocket hello"
            assert bob_event["conversation_id"] == conv_id
            assert bob_event["conversation_type"] == "direct"
            msg2_id = bob_event["id"]

            alice_ack = alice_ws.receive_json()
            while alice_ack.get("type") == "presence":
                alice_ack = alice_ws.receive_json()
            assert alice_ack["type"] == "message_sent"
            assert alice_ack["delivery_status"] == "delivered"

            # 18: Bob marks messages read -> Alice receives messages_read over WS
            read_res = client.post(f"/messages/read/{alice_id}", headers=bob_headers)
            assert read_res.status_code == 200
            assert read_res.json()["updated"] >= 2

            read_event = alice_ws.receive_json()
            assert read_event["type"] == "messages_read"
            assert msg1_id in read_event["message_ids"]
            assert msg2_id in read_event["message_ids"]

    # Toggle read receipts off & test single-message read
    toggle_res = client.patch(
        "/users/me/settings",
        json={"read_receipts_enabled": False},
        headers=bob_headers,
    )
    assert toggle_res.status_code == 200
    assert toggle_res.json()["read_receipts_enabled"] is False
    client.patch(
        "/users/me/settings",
        json={"read_receipts_enabled": True},
        headers=bob_headers,
    )

    # 3: Edit message
    edit_res = client.patch(
        f"/messages/{msg1_id}",
        json={"content": "Hello Bob (edited)!"},
        headers=alice_headers,
    )
    assert edit_res.status_code == 200
    assert edit_res.json()["edited"] is True
    assert edit_res.json()["content"] == "Hello Bob (edited)!"

    # 6: Reply to message
    reply_res = client.post(
        f"/messages/{msg1_id}/reply",
        json={"content": "Got your edited message!"},
        headers=bob_headers,
    )
    assert reply_res.status_code == 201
    assert reply_res.json()["reply_to"] == msg1_id

    # 7: Forward message to Charlie
    fwd_res = client.post(
        f"/messages/{msg1_id}/forward",
        json={"receiver_id": charlie_id},
        headers=bob_headers,
    )
    assert fwd_res.status_code == 201
    assert fwd_res.json()["forwarded_from"] == msg1_id
    assert fwd_res.json()["content"] == "Hello Bob (edited)!"

    # 8: Copy message
    copy_res = client.get(f"/messages/{msg1_id}/copy", headers=bob_headers)
    assert copy_res.status_code == 200
    assert copy_res.json()["copy_text"] == "Hello Bob (edited)!"

    # 9: React & remove reaction
    react_add = client.post(
        f"/messages/{msg1_id}/reaction",
        json={"emoji": "👍"},
        headers=bob_headers,
    )
    assert react_add.status_code == 200
    assert len(react_add.json()["reactions"]) == 1

    react_del = client.delete(
        f"/messages/{msg1_id}/reaction?emoji=👍",
        headers=bob_headers,
    )
    assert react_del.status_code == 200
    assert react_del.json()["reactions"] == []

    # 10: Star & list starred & unstar
    assert (
        client.post(f"/messages/{msg1_id}/star", headers=bob_headers).status_code == 200
    )
    starred_list = client.get("/messages/starred", headers=bob_headers)
    assert starred_list.status_code == 200
    assert any(m["id"] == msg1_id for m in starred_list.json())
    assert (
        client.delete(f"/messages/{msg1_id}/star", headers=bob_headers).status_code
        == 200
    )

    # 11: Pin & list pinned & unpin
    assert (
        client.post(f"/messages/{msg1_id}/pin", headers=bob_headers).status_code == 200
    )
    pinned_list = client.get(
        f"/messages/pinned?other_user_id={alice_id}",
        headers=bob_headers,
    )
    assert pinned_list.status_code == 200
    assert any(m["id"] == msg1_id for m in pinned_list.json())

    # 12: Search message (uses ProcessPoolExecutor ranking)
    search_res = client.get("/messages/search?q=edited", headers=bob_headers)
    assert search_res.status_code == 200
    assert len(search_res.json()) >= 1
    assert "relevance_score" in search_res.json()[0]

    # 13: Mark message as unread
    msg_unread_res = client.post(f"/messages/{msg1_id}/unread", headers=bob_headers)
    assert msg_unread_res.status_code == 200
    conv_list = client.get("/conversations", headers=bob_headers)
    assert conv_list.status_code == 200
    assert any(conv["unread"] for conv in conv_list.json())

    # 14: View message information
    info_res = client.get(f"/messages/{msg1_id}/info", headers=bob_headers)
    assert info_res.status_code == 200
    info_json = info_res.json()
    assert info_json["message_id"] == msg1_id
    assert info_json["is_pinned"] is True
    assert info_json["unread_by_me"] is True

    # 15: Share media and documents (ThreadPoolExecutor + ProcessPoolExecutor)
    png_header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x20\x08\x06\x00\x00\x00"
    media_res = client.post(
        "/messages/media",
        data={"receiver_id": bob_id, "content": "Project diagram"},
        files={"file": ("diagram.png", png_header, "image/png")},
        headers=alice_headers,
    )
    assert media_res.status_code == 201
    media_json = media_res.json()
    assert media_json["message_type"] == "image"
    assert media_json["attachment"]["width"] == 16
    assert media_json["attachment"]["height"] == 32
    assert len(media_json["attachment"]["sha256"]) == 64

    # Download allowed for Bob, denied (404) for Charlie
    dl_bob = client.get(media_json["attachment"]["url"], headers=bob_headers)
    assert dl_bob.status_code == 200
    assert dl_bob.content == png_header
    dl_charlie = client.get(media_json["attachment"]["url"], headers=charlie_headers)
    assert dl_charlie.status_code == 404

    # 16: Send voice messages (ProcessPoolExecutor waveform + ThreadPoolExecutor write)
    fake_audio = bytes(range(256)) * 4
    voice_res = client.post(
        "/messages/voice",
        data={"receiver_id": bob_id, "duration_seconds": "2.4"},
        files={"file": ("note.webm", fake_audio, "audio/webm")},
        headers=alice_headers,
    )
    assert voice_res.status_code == 201
    voice_json = voice_res.json()
    assert voice_json["message_type"] == "voice"
    assert len(voice_json["attachment"]["waveform"]) == 24
    assert voice_json["attachment"]["duration_seconds"] == 2.4

    # 17: Manage disappearing messages
    dis_res = client.put(
        f"/conversations/{conv_id}/disappearing",
        json={"disappearing_seconds": 30},
        headers=alice_headers,
    )
    assert dis_res.status_code == 200
    assert dis_res.json()["disappearing_seconds"] == 30

    exp_msg = client.post(
        "/messages",
        json={"receiver_id": bob_id, "content": "Secret ephemeral note"},
        headers=alice_headers,
    )
    assert exp_msg.status_code == 201
    assert exp_msg.json()["expires_at"] is not None

    # Force expiry in DB and verify purge removes it from DB & history
    exp_oid = ObjectId(exp_msg.json()["id"])
    for doc in db["messages"].docs:
        if doc["_id"] == exp_oid:
            doc["expires_at"] = datetime.now(UTC) - timedelta(seconds=5)

    purge_res = client.delete("/messages/expired/purge", headers=alice_headers)
    assert purge_res.status_code == 200
    assert purge_res.json()["purged_count"] == 1
    history_after_purge = client.get(f"/messages/{bob_id}", headers=alice_headers)
    assert all(m["id"] != str(exp_oid) for m in history_after_purge.json())

    # 4 & 5: Delete for me & delete for everyone
    del_me = client.delete(f"/messages/{msg1_id}/me", headers=bob_headers)
    assert del_me.status_code == 200
    # Alice still sees msg1, Bob does not
    assert any(
        m["id"] == msg1_id
        for m in client.get(f"/messages/{bob_id}", headers=alice_headers).json()
    )
    assert all(
        m["id"] != msg1_id
        for m in client.get(f"/messages/{alice_id}", headers=bob_headers).json()
    )

    del_all = client.delete(f"/messages/{msg1_id}/everyone", headers=alice_headers)
    assert del_all.status_code == 200
    assert all(
        m["id"] != msg1_id
        for m in client.get(f"/messages/{bob_id}", headers=alice_headers).json()
    )

    # Chat export via ProcessPoolExecutor
    export_res = client.get(f"/messages/{bob_id}/export", headers=alice_headers)
    assert export_res.status_code == 200
    assert export_res.json()["worker_pid"] != os.getpid()

    # Multithreading & Multiprocessing telemetry verification
    conc_res = client.get("/system/concurrency")
    assert conc_res.status_code == 200
    conc = conc_res.json()
    assert conc["thread_pool_active"] is True
    assert conc["process_pool_active"] is True
    assert conc["audit_thread_alive"] is True
    assert conc["total_threaded_io_tasks"] >= 2
    assert conc["total_multiprocess_cpu_tasks"] >= 4
    assert conc["total_audit_events"] >= 1
    assert any(pid != os.getpid() for pid in conc["recent_worker_pids"])
