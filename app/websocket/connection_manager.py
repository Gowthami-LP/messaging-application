from fastapi import WebSocket, WebSocketDisconnect


class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: dict[str, WebSocket] = {}

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections[user_id] = websocket
        print(f"{user_id} connected")

    def disconnect(
        self,
        user_id: str,
        websocket: WebSocket | None = None,
    ) -> None:
        if websocket is None or self.active_connections.get(user_id) is websocket:
            self.active_connections.pop(user_id, None)
            print(f"{user_id} disconnected")

    async def send_personal_message(
        self,
        user_id: str,
        message: dict,
    ) -> bool:
        websocket = self.active_connections.get(user_id)
        if websocket is None:
            return False

        try:
            await websocket.send_json(message)
        except WebSocketDisconnect:
            self.disconnect(user_id, websocket)
            return False
        return True


manager = ConnectionManager()
