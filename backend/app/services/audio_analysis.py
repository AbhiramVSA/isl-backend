"""Distress cues in a caller's background audio, scored by the isl-recognition-safety service."""

import asyncio
import json
import logging
import re
import time
from collections import deque
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db import SessionLocal
from app.models import Office, Priority, Report, ReportHistory
from app.services import fcm, pipelines, voice_settings
from app.services.realtime import realtime_hub

logger = logging.getLogger(__name__)

PIPELINE = "audio"
RAISED = {Priority.NORMAL: Priority.HIGH, Priority.HIGH: Priority.CRITICAL}
DISTRESS_FLAGS = ("scream", "fear", "keywords", "composite")
DISTRESS_LEVELS = {"elevated", "critical"}


async def analyze_audio_bytes(data: bytes, filename: str, content_type: str) -> dict[str, Any]:
    """Scores one clip and stores nothing. Raises httpx errors as they come."""
    url = settings.isl_recognition_url.rstrip("/") + "/api/audio/analyze"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.audio_analysis_timeout_seconds, connect=10.0)
    ) as client:
        response = await client.post(url, files={"file": (filename, data, content_type)})
    response.raise_for_status()
    return response.json()


async def _fetch(key: str) -> dict[str, Any]:
    path = settings.upload_dir / "audio" / key
    return await analyze_audio_bytes(path.read_bytes(), key, "audio/mp4")


def distress(result: dict[str, Any]) -> dict[str, bool]:
    """Which signals cross their threshold. Fields an older service leaves out count as quiet."""
    limits = voice_settings.current()
    keywords = result.get("keywords") or []
    keyword_score = result.get("keyword_score")
    keyword_hit = (
        bool(keywords) and keyword_score >= 0.6
        if isinstance(keyword_score, int | float)
        else bool(keywords)
    )
    return {
        "scream": (result.get("scream") or 0) >= limits.audio_scream_threshold,
        "fear": (result.get("fear") or 0) >= limits.audio_fear_threshold,
        "keywords": keyword_hit,
        "composite": (result.get("distress_score") or 0) >= limits.audio_distress_threshold
        or result.get("distress_level") in DISTRESS_LEVELS,
    }


def distress_level(analysis: dict[str, Any]) -> str:
    """The service's level; clips scored before it sent one fall back to their stored flags."""
    flagged = any((analysis.get("distress") or {}).values())
    return analysis.get("distress_level") or ("elevated" if flagged else "none")


def _require_scores(result: dict[str, Any]) -> None:
    model_errors = result.get("model_errors")
    if isinstance(model_errors, dict) and {"sounds", "emotion", "speech"} <= set(model_errors):
        details = "; ".join(f"{k}: {v}" for k, v in model_errors.items())
        raise RuntimeError(f"All audio models failed: {details}")


def _details(analysis: dict[str, Any]) -> dict[str, Any]:
    return {
        "scream": analysis.get("scream"),
        "fear": analysis.get("fear"),
        "distress_level": distress_level(analysis),
        "keywords": analysis.get("keywords") or [],
        "transcript": analysis.get("transcript") or "",
    }


async def analyze_audio(
    public_id: str, key: str, actor: tuple[str, int | None] = ("SYSTEM", None)
) -> None:
    """Background task: scores one clip. A failure is recorded on its PIPELINE_RUN row."""
    if not voice_settings.current().audio_analysis_enabled:
        return
    with suppress(Exception):
        alert = await pipelines.run(public_id, PIPELINE, key, lambda: _score(public_id, key), actor)
        # After the run, so a slow push does not count as processing time.
        if alert:
            await push_distress(public_id, *alert)


async def push_distress(public_id: str, office_id: int, body: str) -> None:
    await fcm.notify_office_officers(
        office_id,
        "Distress heard in caller audio",
        body,
        {"type": "audio_distress", "report_id": public_id},
        duty=("on_duty", "break"),
        channel_id=fcm.EMERGENCY_ALERTS,
        # Clips arrive every half minute: update one alert instead of stacking them.
        tag=f"audio_distress:{public_id}",
    )


def push_body(report: Report, result: dict[str, Any]) -> str:
    name = report.reference_code or report.title or report.category
    heard = (
        f"“{result['transcript']}”" if result.get("transcript") else "Open the report to listen."
    )
    return f"{name}: {heard}"


def record_scores(
    db: AsyncSession,
    report: Report,
    clip: ReportHistory,
    result: dict[str, Any],
    already_raised: bool,
) -> dict[str, Any] | None:
    """Stores the scores on the clip's AUDIO_ADDED row; the first distress clip raises priority
    one level. Returns the realtime event for a distressed clip. The caller commits."""
    flags = distress(result)
    # Reassigned, not mutated: the JSON column does not track in-place changes.
    analysis = {**result, "distress": flags}
    clip.event_metadata = {**clip.event_metadata, "analysis": analysis}
    if not any(flags.values()):
        return None
    details = _details(analysis)
    if not already_raised:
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
                    "key": clip.event_metadata["key"],
                    "old": old.value,
                    "new": report.priority.value,
                    **details,
                    "distress_score": result.get("distress_score"),
                    "triggers": result.get("triggers") or [],
                },
            )
        )
    return {"type": "report.audio_distress", "report_id": report.public_id, **details}


async def _score(public_id: str, key: str) -> tuple[int, str] | None:
    """Returns (office id, text) when officers should be pushed about this clip."""
    result = await _fetch(key)
    _require_scores(result)
    async with SessionLocal() as db:
        report = await db.scalar(select(Report).where(Report.public_id == public_id))
        if report is None:
            return None
        rows = (
            await db.scalars(
                select(ReportHistory).where(
                    ReportHistory.report_id == report.id,
                    ReportHistory.event.in_(["AUDIO_ADDED", "AUDIO_DISTRESS"]),
                )
            )
        ).all()
        clip = next(
            (r for r in rows if r.event == "AUDIO_ADDED" and r.event_metadata.get("key") == key),
            None,
        )
        if clip is None:
            raise LookupError("This clip is no longer on the report.")
        before = clip.event_metadata.get("analysis") or {}
        already_alerted = any((before.get("distress") or {}).values())
        already_raised = any(r.event == "AUDIO_DISTRESS" for r in rows)
        event = record_scores(db, report, clip, result, already_raised)
        await db.commit()
        office_id = report.office_id
    await realtime_hub.office_event(office_id, {"type": "report.audio", "report_id": public_id})
    if event is None:
        return None
    await realtime_hub.office_event(office_id, event)
    # Running a clip again must not page the office about it twice.
    return None if already_alerted else (office_id, push_body(report, result))


# --- held clips: recorded while the caller has no open report -----------------

AMBIENT_EXPIRY = timedelta(hours=1)
# As upload_audio names clips. Anything else in a URL is refused before it is looked up.
AMBIENT_KEY = re.compile(r"[0-9]+-[0-9a-f]{32}\.m4a")
# Newest last, in memory only: a restart forgets them.
_ambient_alerts: deque[dict[str, Any]] = deque(maxlen=20)
# One at a time, so phones that are only listening never crowd out clips from open reports.
_screening = asyncio.Semaphore(1)


def held_clip(user_id: int, key: str) -> Path:
    return settings.upload_dir / "audio" / "held" / str(user_id) / key


def sidecar(clip: Path) -> Path:
    """Where a held clip's scores wait until a report claims the clip."""
    return clip.with_name(f"{clip.name}.analysis.json")


def read_sidecar(path: Path) -> dict[str, Any] | None:
    try:
        scores = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return scores if isinstance(scores, dict) else None


def ambient_alerts() -> list[dict[str, Any]]:
    """Critical detections from the last hour that no report has claimed, newest first."""
    cutoff = datetime.now(UTC) - AMBIENT_EXPIRY
    while _ambient_alerts and _ambient_alerts[0]["detected_at"] < cutoff:
        _ambient_alerts.popleft()
    return list(reversed(_ambient_alerts))


def forget_ambient(keys: set[str]) -> None:
    """These clips are on a report now, which carries their alert from here."""
    kept = [alert for alert in _ambient_alerts if alert["key"] not in keys]
    _ambient_alerts.clear()
    _ambient_alerts.extend(kept)


def take_ambient(user_id: int) -> list[dict[str, Any]]:
    """Removes and returns every active alert about this caller. There is no await in here, so two
    officers acting on the same alert cannot both get it."""
    taken = [alert for alert in ambient_alerts() if alert["user_id"] == user_id]
    forget_ambient({alert["key"] for alert in taken})
    return taken


def restore_ambient(alerts: list[dict[str, Any]]) -> None:
    """Puts taken alerts back when acting on them failed."""
    merged = sorted([*_ambient_alerts, *alerts], key=lambda alert: alert["detected_at"])
    _ambient_alerts.clear()
    _ambient_alerts.extend(merged)


def mark_dismissed(alert: dict[str, Any]) -> None:
    """Ends the clip's longer stay: a recording nobody needs is deleted like any other."""
    path = sidecar(held_clip(alert["user_id"], alert["key"]))
    if scores := read_sidecar(path):
        with suppress(OSError):
            path.write_text(json.dumps({**scores, "dismissed": True}))


async def screen_held_audio(user_id: int, key: str) -> None:
    """Background task: scores a held clip ahead of time, so a report filed next starts with the
    result. Officers hear about it only when the service itself calls the clip critical."""
    if not voice_settings.current().audio_analysis_enabled:
        return
    clip = held_clip(user_id, key)
    try:
        async with _screening:
            if not clip.is_file():  # claimed or expired while waiting its turn
                return
            started, clock = datetime.now(UTC), time.monotonic()
            result = await analyze_audio_bytes(clip.read_bytes(), key, "audio/mp4")
            ms = round((time.monotonic() - clock) * 1000)
        _require_scores(result)
        analysis = {**result, "distress": distress(result)}
        if not clip.is_file():  # claimed meanwhile: the report scores it and raises the alert
            return
        timing = {
            "started_at": started.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "ms": ms,
        }
        sidecar(clip).write_text(json.dumps({**result, "run": timing}))
        if distress_level(analysis) == "critical":
            await _raise_ambient(user_id, key, analysis, clip)
    except Exception as exc:
        # Nothing is lost: the clip is scored again if a report claims it.
        logger.warning("screening held clip %s failed: %s", key, pipelines.describe(exc))


async def _raise_ambient(user_id: int, key: str, analysis: dict[str, Any], clip: Path) -> None:
    """Tells the office that handled this caller's last report, or every office if there is none."""
    async with SessionLocal() as db:
        last = await db.scalar(
            select(Report)
            .join(Office, Office.id == Report.office_id)
            .where(Report.user_id == user_id, Office.active.is_(True))
            .order_by(Report.created_at.desc(), Report.id.desc())
            .limit(1)
        )
    if not clip.is_file():
        return
    alert = {
        "user_id": user_id,
        "key": key,
        **_details(analysis),
        "distress_score": analysis.get("distress_score"),
        "detected_at": datetime.now(UTC),
        "office_id": last.office_id if last else None,
        "last_report_id": last.public_id if last else None,
        "last_reference_code": last.reference_code if last else None,
    }
    _ambient_alerts.append(alert)
    event = {
        "type": "voice.ambient_distress",
        **alert,
        "detected_at": alert["detected_at"].isoformat(),
    }
    if last:
        await realtime_hub.office_event(last.office_id, event)
    else:
        await realtime_hub.staff_event(event)
