from fastapi import APIRouter

from app.database.mongodb import database

router = APIRouter()


@router.get("/health")
async def health_check():
    await database.command("ping")
    return {
        "status": "healthy",
        "application": "Messaging Application",
        "database": "connected",
    }
