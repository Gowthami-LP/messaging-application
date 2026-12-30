from fastapi import APIRouter

from app.database.mongodb import database
from app.services.concurrency_service import concurrency_manager

router = APIRouter()


@router.get("/health")
async def get_health_status():
    """Verify API availability and confirm connectivity to MongoDB."""
    await database.command("ping")
    return {
        "status": "healthy",
        "application": "Messaging Application",
        "database": "connected",
    }


@router.get("/system/concurrency")
async def get_concurrency_status():
    """Return runtime status for thread pool, process pool, and audit worker metrics."""
    return concurrency_manager.get_status()
