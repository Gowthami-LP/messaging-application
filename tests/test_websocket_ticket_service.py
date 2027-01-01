from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.database import mongodb
from app.services import websocket_ticket_service
from app.utils.auth_helpers import hash_token


@pytest.mark.asyncio
async def test_create_ticket_stores_only_hash_and_expiry(monkeypatch):
    tickets = SimpleNamespace(insert_one=AsyncMock(return_value=None))
    monkeypatch.setattr(mongodb, "database", {"websocket_tickets": tickets})

    ticket = await websocket_ticket_service.create_ticket("user-1", "session-1")

    document = tickets.insert_one.await_args.args[0]
    assert document["ticket_hash"] == hash_token(ticket)
    assert document["user_id"] == "user-1"
    assert document["session_id"] == "session-1"
    assert document["expires_at"] - document["created_at"] == timedelta(
        seconds=websocket_ticket_service.WEBSOCKET_TICKET_TTL_SECONDS
    )
    assert document["ticket_hash"] != ticket


@pytest.mark.asyncio
async def test_consume_ticket_looks_up_hash_and_only_valid_expiry(monkeypatch):
    expected_record = {"user_id": "user-1"}
    find_one_and_delete = AsyncMock(return_value=expected_record)
    tickets = SimpleNamespace(find_one_and_delete=find_one_and_delete)
    monkeypatch.setattr(mongodb, "database", {"websocket_tickets": tickets})
    ticket = "one-time-ticket"

    result = await websocket_ticket_service.consume_ticket(ticket)

    assert result == expected_record
    query = find_one_and_delete.await_args.args[0]
    assert query["ticket_hash"] == hash_token(ticket)
    assert query["expires_at"]["$gt"] <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_consume_ticket_rejects_empty_ticket_without_database_call(monkeypatch):
    find_one_and_delete = AsyncMock()
    tickets = SimpleNamespace(find_one_and_delete=find_one_and_delete)
    monkeypatch.setattr(mongodb, "database", {"websocket_tickets": tickets})

    assert await websocket_ticket_service.consume_ticket("") is None
    find_one_and_delete.assert_not_awaited()
