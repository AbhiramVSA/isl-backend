"""Health of everything the console depends on, in one place."""

import asyncio
import shutil
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.pipelines import ServiceHealth, service_health
from app.core.config import settings
from app.db import get_db
from app.dependencies import Principal, require_officer
from app.models import DeviceToken
from app.services import fcm

router = APIRouter(prefix="/officer/system", tags=["Operations"])


class DatabaseHealth(BaseModel):
    ok: bool
    latency_ms: float


class PushHealth(BaseModel):
    configured: bool
    project_id_set: bool
    active_tokens_total: int


class FolderHealth(BaseModel):
    writable: bool
    free_gb: float | None  # null when the folder is missing


class StorageHealth(BaseModel):
    uploads: FolderHealth
    recordings: FolderHealth


class LiveKitHealth(BaseModel):
    configured: bool  # settings only; the server itself is not contacted


class SystemHealth(BaseModel):
    checked_at: datetime
    database: DatabaseHealth
    recognition: ServiceHealth
    push: PushHealth
    storage: StorageHealth
    livekit: LiveKitHealth


def _folder(path: Path) -> FolderHealth:
    try:
        free_gb = round(shutil.disk_usage(path).free / 1024**3, 1)
    except OSError:
        return FolderHealth(writable=False, free_gb=None)
    try:
        # Really writes: permission bits miss a full disk and a read-only mount.
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"ok")
    except OSError:
        return FolderHealth(writable=False, free_gb=free_gb)
    return FolderHealth(writable=True, free_gb=free_gb)


def _livekit_configured() -> bool:
    if not (settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret):
        return False
    # The built-in development keys only fit the local LiveKit container.
    return settings.environment != "production" or settings.livekit_api_key != "devkey"


@router.get("/health", response_model=SystemHealth, summary="Health of every service")
async def system_health(
    _principal: Principal = Depends(require_officer), db: AsyncSession = Depends(get_db)
) -> SystemHealth:
    started = time.monotonic()
    answer = await db.scalar(text("SELECT 1"))
    latency_ms = round((time.monotonic() - started) * 1000, 1)
    tokens = await db.scalar(select(func.count()).where(DeviceToken.active.is_(True)))
    await db.commit()  # the checks below can take seconds; hold no connection through them
    recognition, uploads, recordings = await asyncio.gather(
        service_health(),
        asyncio.to_thread(_folder, settings.upload_dir),
        asyncio.to_thread(_folder, settings.recording_dir),
    )
    return SystemHealth(
        checked_at=datetime.now(UTC),
        database=DatabaseHealth(ok=answer == 1, latency_ms=latency_ms),
        recognition=recognition,
        push=PushHealth(
            configured=fcm.is_configured(),
            project_id_set=fcm.project_id_set(),
            active_tokens_total=tokens or 0,
        ),
        storage=StorageHealth(uploads=uploads, recordings=recordings),
        livekit=LiveKitHealth(configured=_livekit_configured()),
    )
