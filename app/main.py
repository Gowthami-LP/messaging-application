import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config.settings import settings
from app.database.mongodb import close_database, connect_database
from app.routes.auth import router as auth_router
from app.routes.calls import router as calls_router
from app.routes.chat import router as chat_router
from app.routes.conversations import router as conversations_router
from app.routes.groups import router as groups_router
from app.routes.health import router as health_router
from app.routes.message_interactions import router as message_interactions_router
from app.routes.messages import router as messages_router
from app.routes.security import router as security_router
from app.routes.users import router as users_router
from app.services.concurrency_service import concurrency_manager
from app.services.message_service import purge_expired_messages


async def _disappearing_cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.DISAPPEARING_CLEANUP_INTERVAL_SECONDS)
        with suppress(Exception):
            await purge_expired_messages()


@asynccontextmanager
async def lifespan(_: FastAPI):
    Path(settings.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    concurrency_manager.start()
    cleanup_task: asyncio.Task | None = None
    try:
        await connect_database()
        cleanup_task = asyncio.create_task(_disappearing_cleanup_loop())
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
        await close_database()
        concurrency_manager.stop()


app = FastAPI(
    title=settings.APP_NAME,
    description="Real-Time Messaging and File Sharing API",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    # The default response echoes the input, which would include passwords.
    errors = [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router)
app.include_router(auth_router)
app.include_router(security_router)
app.include_router(chat_router)
app.include_router(calls_router)
app.include_router(groups_router)
app.include_router(messages_router)
app.include_router(message_interactions_router)
app.include_router(conversations_router)
app.include_router(users_router)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/ui", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="ui")


@app.get("/")
async def root():
    return {
        "message": f"Welcome to {settings.APP_NAME}",
        "ui": "/ui",
        "docs": "/docs",
    }
