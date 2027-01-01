from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from app.database.mongodb import database
from app.services.concurrency_service import concurrency_manager
from app.utils.logging_config import get_logger

router = APIRouter()
logger = get_logger("health")


@router.get("/health")
async def get_health_status():
    """Verify API availability and confirm connectivity to MongoDB."""
    try:
        await database.command("ping")
    except PyMongoError:
        logger.exception("Health check failed: MongoDB unreachable")
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "application": "Messaging Application",
                "database": "disconnected",
            },
        )
    return {
        "status": "healthy",
        "application": "Messaging Application",
        "database": "connected",
    }


@router.get("/system/concurrency")
async def get_concurrency_status():
    """Return runtime status for thread pool, process pool, and audit worker metrics."""
    return concurrency_manager.get_status()
