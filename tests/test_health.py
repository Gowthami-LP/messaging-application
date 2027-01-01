from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from app.routes import health


@pytest.mark.asyncio
async def test_health_status_reports_database_connected(monkeypatch):
    database = SimpleNamespace(command=AsyncMock(return_value={"ok": 1}))
    monkeypatch.setattr(health, "database", database)

    result = await health.get_health_status()

    assert result["status"] == "healthy"
    assert result["database"] == "connected"


@pytest.mark.asyncio
async def test_health_status_returns_503_when_database_fails(monkeypatch):
    database = SimpleNamespace(command=AsyncMock(side_effect=PyMongoError("offline")))
    monkeypatch.setattr(health, "database", database)

    result = await health.get_health_status()

    assert isinstance(result, JSONResponse)
    assert result.status_code == 503
    assert result.body == (
        b'{"status":"unhealthy","application":"Messaging Application",'
        b'"database":"disconnected"}'
    )
