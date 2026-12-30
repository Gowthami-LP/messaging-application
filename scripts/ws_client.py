import argparse
import asyncio
import getpass
import json
from urllib.parse import urlencode

import websockets


async def receive_messages(websocket):
    try:
        async for message in websocket:
            data = json.loads(message)
            print("\n[RECEIVED]", data)
    except websockets.ConnectionClosed:
        print("\nConnection closed")


async def send_messages(websocket, receiver_id):
    while True:
        try:
            message = await asyncio.to_thread(input, "Enter message: ")
        except EOFError:
            break
        if message.lower() == "exit":
            break
        try:
            await websocket.send(
                json.dumps(
                    {
                        "receiver_id": receiver_id,
                        "content": message,
                    }
                )
            )
        except websockets.ConnectionClosed:
            print("\nConnection closed")
            break


async def main():
    parser = argparse.ArgumentParser(description="Messaging WebSocket client")
    parser.add_argument(
        "--user",
        help="Optional display label; the server uses the JWT subject for identity",
    )
    parser.add_argument(
        "--receiver",
        "--receiver-id",
        dest="receiver_id",
        required=True,
        help="MongoDB ObjectId of the recipient",
    )
    parser.add_argument(
        "--token",
        help="JWT access token (prompted securely if omitted)",
    )
    parser.add_argument(
        "--url",
        default="ws://localhost:8000/ws",
        help="WebSocket endpoint URL",
    )
    args = parser.parse_args()

    if args.user:
        print(f"Client label: {args.user}")

    token = args.token
    if token is None:
        token = await asyncio.to_thread(getpass.getpass, "Access token: ")
    uri = f"{args.url}?{urlencode({'token': token})}"
    async with websockets.connect(uri) as websocket:
        receiver_task = asyncio.create_task(receive_messages(websocket))
        try:
            await send_messages(websocket, args.receiver_id)
        finally:
            receiver_task.cancel()
            try:
                await receiver_task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    asyncio.run(main())
