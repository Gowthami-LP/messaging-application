from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config.settings import settings
from app.database.mongodb import close_database, connect_database
from app.routes.auth import router as auth_router
from app.routes.chat import router as chat_router
from app.routes.conversations import router as conversations_router
from app.routes.health import router as health_router
from app.routes.message_interactions import router as message_interactions_router
from app.routes.messages import router as messages_router
from app.routes.users import router as users_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        await connect_database()
        yield
    finally:
        await close_database()


app = FastAPI(
    title=settings.APP_NAME,
    description="Real-Time Messaging and File Sharing API",
    version="1.0.0",
    lifespan=lifespan,
)
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(messages_router)
app.include_router(message_interactions_router)
app.include_router(conversations_router)
app.include_router(users_router)


@app.get("/")
async def root():
    return {"message": f"Welcome to {settings.APP_NAME}"}
