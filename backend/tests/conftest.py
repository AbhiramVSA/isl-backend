import os
import tempfile

os.environ["ENVIRONMENT"] = "test"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_incident.db"
os.environ["SECRET_KEY"] = "test-secret-key-with-sufficient-length"
os.environ["GOOGLE_MAPS_SERVER_KEY"] = ""
# No recognition service in tests; the audio analysis test turns this on with a fake.
os.environ["AUDIO_ANALYSIS_ENABLED"] = "false"
# Uploaded photos and videos go to a throwaway folder, not the real uploads/.
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="equal-test-")

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.mobile import _failures
from app.db import Base, SessionLocal, engine
from app.main import app, rate_windows


@pytest.fixture(autouse=True)
async def clean_database():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    # The limiter is process-wide; without this, later tests hit 429 on /auth/.
    rate_windows.clear()
    _failures.clear()
    yield


@pytest.fixture
async def db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
