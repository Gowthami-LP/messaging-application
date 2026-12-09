from fastapi import WebSocket, WebSocketDisconnect


class ConnectionManager:
    """Track all live tabs per authenticated user."""

    def __init__(self) -> None:
        self.active_connections: dict[str, set[WebSocket]] = {}

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        was_online = bool(self.active_connections.get(user_id))
        self.active_connections.setdefault(user_id, set()).add(websocket)
        if was_online:
            return
        for peer_id, sockets in list(self.active_connections.items()):
            if peer_id != user_id:
                for peer_socket in list(sockets):
                    try:
                        await peer_socket.send_json(
                            {"type": "presence", "user_id": user_id, "online": True}
                        )
                    except WebSocketDisconnect:
                        self.disconnect(peer_id, peer_socket)
        for peer_id, sockets in list(self.active_connections.items()):
            if peer_id != user_id:
                for socket in list(self.active_connections[user_id]):
                    try:
                        await socket.send_json(
                            {"type": "presence", "user_id": peer_id, "online": True}
                        )
                    except WebSocketDisconnect:
                        self.disconnect(user_id, socket)

    def disconnect(self, user_id: str, websocket: WebSocket | None = None) -> None:
        sockets = self.active_connections.get(user_id)
        if not sockets:
            return
        if websocket is None:
            sockets.clear()
        else:
            sockets.discard(websocket)
        if sockets:
            return
        self.active_connections.pop(user_id, None)
        import asyncio

        for peer_id in list(self.active_connections):
            asyncio.create_task(
                self.send_personal_message(
                    peer_id, {"type": "presence", "user_id": user_id, "online": False}
                )
            )

    async def send_personal_message(self, user_id: str, message: dict) -> bool:
        sockets = self.active_connections.get(user_id)
        if not sockets:
            return False
        delivered = False
        for websocket in list(sockets):
            try:
                await websocket.send_json(message)
                delivered = True
            except (WebSocketDisconnect, RuntimeError):
                self.disconnect(user_id, websocket)
        return delivered


manager = ConnectionManager()
