from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect

from app.utils.logging_config import get_logger

logger = get_logger("websocket")


class ConnectionManager:
    """WebSocket connection manager.

    A single user may have several active browser windows/tabs, so each
    user_id maps to a list of WebSocket connections. Broadcast-style helpers
    deliver to every window of the target user.
    """

    def __init__(self) -> None:
        self.active_connections: dict[str, list[WebSocket]] = {}

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.setdefault(user_id, []).append(websocket)
        logger.info("%s connected", user_id)

    def disconnect(
        self,
        user_id: str,
        websocket: WebSocket | None = None,
    ) -> None:
        conns = self.active_connections.get(user_id)
        if not conns:
            return
        if websocket is None:
            conns.clear()
        else:
            conns[:] = [ws for ws in conns if ws is not websocket]
        if not conns:
            self.active_connections.pop(user_id, None)
        logger.info("%s disconnected", user_id)

    async def close(self, user_id: str, session_id: str | None = None) -> None:
        """Close the user's socket(s) after logout or a password change.

        When ``session_id`` is given only the matching window is closed;
        otherwise all of the user's windows are closed.
        """
        conns = self.active_connections.get(user_id)
        if not conns:
            return
        targets: list[WebSocket] = []
        if session_id is None:
            targets = list(conns)
        else:
            for ws in conns:
                try:
                    if getattr(ws.state, "session_id", None) == session_id:
                        targets.append(ws)
                except AttributeError:
                    continue
        for ws in targets:
            self.disconnect(user_id, ws)
            with suppress(RuntimeError, WebSocketDisconnect):
                await ws.close(code=1008)

    async def send_personal_message(
        self,
        user_id: str,
        message: dict,
    ) -> bool:
        conns = self.active_connections.get(user_id, [])
        if not conns:
            return False

        sent_any = False
        dead: list[WebSocket] = []
        for ws in list(conns):
            try:
                await ws.send_json(message)
                sent_any = True
            except (WebSocketDisconnect, RuntimeError):
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)
        return sent_any


manager = ConnectionManager()
