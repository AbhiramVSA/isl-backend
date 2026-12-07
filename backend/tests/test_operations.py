"""The startup summary line and the /health probe."""

import logging

from sqlalchemy.exc import OperationalError

from app import main
from app.core.config import settings


async def test_startup_logs_one_summary_without_secrets(caplog, monkeypatch):
    monkeypatch.setattr(settings, "isl_recognition_url", "http://user:hunter2@isl:8000")
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        async with main.lifespan(main.app):
            pass
    [line] = [r.getMessage() for r in caplog.records if "Equal API ready" in r.getMessage()]
    for part in (
        "environment=test",
        f"cors_origins={len(settings.cors_origin_list)}",
        "audio_analysis=off",
        "scream_threshold=0.20",
        "fcm=unconfigured",
        "recognition=http://isl:8000",
    ):
        assert part in line
    assert "hunter2" not in line and settings.secret_key not in line


async def test_health_is_503_when_the_database_is_down(client, monkeypatch):
    class Down:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("down"))

    monkeypatch.setattr(main, "engine", Down())
    response = await client.get("/health")
    assert (response.status_code, response.json()) == (503, {"status": "error", "db": "error"})
