"""Distress cues in a caller's background audio, scored by the isl-recognition-safety service."""

import logging
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.db import SessionLocal
from app.models import Priority, Report, ReportHistory
from app.services import pipelines
from app.services.realtime import realtime_hub

logger = logging.getLogger(__name__)

PIPELINE = "audio"
RAISED = {Priority.NORMAL: Priority.HIGH, Priority.HIGH: Priority.CRITICAL}


async def _fetch(key: str) -> dict[str, Any]:
    path = settings.upload_dir / "audio" / key
    url = settings.isl_recognition_url.rstrip("/") + "/api/audio/analyze"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.audio_analysis_timeout_seconds, connect=10.0)
    ) as client:
        with path.open("rb") as clip:
            response = await client.post(url, files={"file": (key, clip, "audio/mp4")})
    response.raise_for_status()
    return response.json()


def distress(result: dict[str, Any]) -> dict[str, bool]:
    return {
        "scream": result.get("scream", 0) >= settings.audio_scream_threshold,
        "fear": result.get("fear", 0) >= settings.audio_fear_threshold,
    }


async def analyze_audio(
    public_id: str, key: str, actor: tuple[str, int | None] = ("SYSTEM", None)
) -> None:
    """Background task: scores one clip. A failure is recorded on its PIPELINE_RUN row."""
    if not settings.audio_analysis_enabled:
        return
    with suppress(Exception):
        await pipelines.run(public_id, PIPELINE, key, lambda: _score(public_id, key), actor)


async def _score(public_id: str, key: str) -> None:
    """Stores the scores on the clip's AUDIO_ADDED row; the first distress clip raises priority one level."""
    result = await _fetch(key)
    async with SessionLocal() as db:
        report = await db.scalar(select(Report).where(Report.public_id == public_id))
        if report is None:
            return
        rows = (
            await db.scalars(
                select(ReportHistory).where(
                    ReportHistory.report_id == report.id,
                    ReportHistory.event.in_(["AUDIO_ADDED", "AUDIO_DISTRESS"]),
                )
            )
        ).all()
        clip = next((r for r in rows if r.event_metadata.get("key") == key), None)
        if clip is None:
            raise LookupError("This clip is no longer on the report.")
        # Reassigned, not mutated: the JSON column does not track in-place changes.
        flags = distress(result)
        clip.event_metadata = {**clip.event_metadata, "analysis": {**result, "distress": flags}}
        already_raised = any(r.event == "AUDIO_DISTRESS" for r in rows)
        if any(flags.values()) and not already_raised:
            old = report.priority
            report.priority = RAISED.get(old, old)
            report.updated_at = datetime.now(UTC)
            db.add(
                ReportHistory(
                    report_id=report.id,
                    actor_type="SYSTEM",
                    actor_id=None,
                    event="AUDIO_DISTRESS",
                    new_status=report.status.value,
                    event_metadata={
                        "key": key,
                        "old": old.value,
                        "new": report.priority.value,
                        "scream": result.get("scream"),
                        "fear": result.get("fear"),
                    },
                )
            )
        await db.commit()
        office_id = report.office_id
    await realtime_hub.office_event(office_id, {"type": "report.audio", "report_id": public_id})
