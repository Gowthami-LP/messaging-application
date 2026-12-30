import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pymongo.errors import PyMongoError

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
from app.utils.logging_config import configure_logging, get_logger, log_activity


async def _disappearing_cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.DISAPPEARING_CLEANUP_INTERVAL_SECONDS)
        with suppress(Exception):
            await purge_expired_messages()


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    Path(settings.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    concurrency_manager.start()
    log_activity("app_startup", details={"env": settings.APP_ENV})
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
        log_activity("app_shutdown")


app = FastAPI(
    title=settings.APP_NAME,
    description="Real-Time Messaging and File Sharing API",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def log_http_requests(request: Request, call_next):
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        get_logger("http").exception(
            "Unhandled error on %s %s (%sms)",
            request.method,
            request.url.path,
            duration_ms,
        )
        raise
    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    level = logging.WARNING if response.status_code >= 400 else logging.INFO
    log_activity(
        "http_request",
        details={
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
        },
        level=level,
    )
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # The default response echoes the input, which would include passwords.
    errors = [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    log_activity(
        "validation_error",
        details={"path": request.url.path, "errors": errors},
        level=logging.WARNING,
    )
    return JSONResponse({"detail": errors}, status_code=422)


@app.exception_handler(PyMongoError)
async def database_error(request: Request, exc: PyMongoError):
    get_logger("database").exception(
        "Database error on %s %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        {"detail": "Database temporarily unavailable"},
        status_code=503,
    )


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    get_logger("http").exception(
        "Unhandled exception on %s %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        {"detail": "Internal server error"},
        status_code=500,
    )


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
