from unittest.mock import AsyncMock

import pytest

from app.websocket.connection_manager import ConnectionManager


class FakeWebSocket:
    def __init__(self):
        self.accept = AsyncMock()
        self.send_json = AsyncMock()


@pytest.mark.asyncio
async def test_user_events_reach_each_active_browser_window():
    manager = ConnectionManager()
    first_window = FakeWebSocket()
    second_window = FakeWebSocket()

    await manager.connect("user-a", first_window)
    await manager.connect("user-a", second_window)
    sent = await manager.send_personal_message(
        "user-a", {"type": "new_message", "conversation_id": "conv-a"}
    )

    assert sent is True
    first_window.send_json.assert_awaited_once_with(
        {"type": "new_message", "conversation_id": "conv-a"}
    )
    second_window.send_json.assert_awaited_once_with(
        {"type": "new_message", "conversation_id": "conv-a"}
    )
    manager.disconnect("user-a", first_window)
    assert "user-a" in manager.active_connections
    manager.disconnect("user-a", second_window)
    assert "user-a" not in manager.active_connections
