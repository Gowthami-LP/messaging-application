from fastapi import APIRouter

from app.database.mongodb import database
from app.services.concurrency_service import concurrency_manager

router = APIRouter()


@router.get("/health")
async def health_check():
    await database.command("ping")
    return {
        "status": "healthy",
        "application": "Messaging Application",
        "database": "connected",
    }


@router.get("/system/concurrency")
async def concurrency_status():
    return concurrency_manager.get_status()
