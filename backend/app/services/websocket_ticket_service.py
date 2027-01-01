"""Create and consume short-lived, single-use WebSocket tickets."""

from datetime import UTC, datetime, timedelta

from app.database import mongodb
from app.utils.auth_helpers import generate_token, hash_token

WEBSOCKET_TICKET_TTL_SECONDS = 60


async def create_ticket(user_id: str, session_id: str) -> str:
    """Create a short-lived WebSocket ticket for an authenticated session."""
    ticket = generate_token()
    now = datetime.now(UTC)

    await mongodb.database["websocket_tickets"].insert_one(
        {
            "ticket_hash": hash_token(ticket),
            "user_id": user_id,
            "session_id": session_id,
            "created_at": now,
            "expires_at": now + timedelta(seconds=WEBSOCKET_TICKET_TTL_SECONDS),
        }
    )

    return ticket


async def consume_ticket(ticket: str) -> dict | None:
    """Atomically consume a valid ticket, preventing reuse."""
    if not ticket:
        return None

    now = datetime.now(UTC)

    return await mongodb.database["websocket_tickets"].find_one_and_delete(
        {
            "ticket_hash": hash_token(ticket),
            "expires_at": {"$gt": now},
        }
    )
