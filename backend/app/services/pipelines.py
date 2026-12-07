"""Tracks each run of a processing pipeline (audio scoring, sign transcription) on a report.

One PIPELINE_RUN history row per attempt, updated when it finishes, so officers can see what
failed and why, and run it again. The results themselves stay where each pipeline puts them.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Report, ReportHistory
from app.services.realtime import realtime_hub

logger = logging.getLogger(__name__)

EVENT = "PIPELINE_RUN"
# A run still "running" after this was cut off (server restart, crash) and will not finish.
STALE_AFTER = timedelta(minutes=15)


def describe(exc: BaseException) -> str:
    """A reason an officer can act on, not a stack trace."""
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, httpx.HTTPStatusError):
        detail = exc.response.text[:300]
        try:
            detail = str(exc.response.json().get("detail", detail))
        except ValueError:
            pass
        return f"Recognition service answered {exc.response.status_code}: {detail}"
    if isinstance(exc, httpx.TimeoutException):
        return "The recognition service took too long to answer."
    if isinstance(exc, httpx.HTTPError):
        return "Could not reach the recognition service."
    if isinstance(exc, FileNotFoundError):
        return "The file is missing on the server."
    return f"{type(exc).__name__}: {exc}"[:300]


def finished_run(
    report: Report, pipeline: str, target: str, timing: dict[str, Any]
) -> ReportHistory:
    """The row for work that was done before the report existed. `timing` has `started_at`,
    `finished_at` and `ms`."""
    return ReportHistory(
        report_id=report.id,
        actor_type="SYSTEM",
        actor_id=None,
        event=EVENT,
        new_status=report.status.value,
        event_metadata={"pipeline": pipeline, "target": target, "status": "done", **timing},
    )


async def _update(row_id: int, changes: dict[str, Any]) -> tuple[int, str] | None:
    async with SessionLocal() as db:
        row = await db.get(ReportHistory, row_id)
        if row is None:
            return None
        row.event_metadata = {**row.event_metadata, **changes}
        report = await db.get(Report, row.report_id)
        await db.commit()
        return (report.office_id, report.public_id) if report else None


async def run[T](
    public_id: str,
    pipeline: str,
    target: str,
    work: Callable[[], Awaitable[T]],
    actor: tuple[str, int | None] = ("SYSTEM", None),
) -> T:
    """Records the attempt around `work`; re-raises its error after recording it."""
    async with SessionLocal() as db:
        report = await db.scalar(select(Report).where(Report.public_id == public_id))
        if report is None:
            raise HTTPException(status_code=404, detail="Report not found")
        row = ReportHistory(
            report_id=report.id,
            actor_type=actor[0],
            actor_id=actor[1],
            event=EVENT,
            new_status=report.status.value,
            event_metadata={
                "pipeline": pipeline,
                "target": target,
                "status": "running",
                "started_at": datetime.now(UTC).isoformat(),
            },
        )
        db.add(row)
        await db.commit()
        row_id, office_id = row.id, report.office_id
    await realtime_hub.office_event(office_id, {"type": "pipeline.updated", "report_id": public_id})

    started = time.monotonic()
    outcome: dict[str, Any] = {"status": "failed", "error": "Cancelled before finishing."}
    try:
        result = await work()
    except Exception as exc:
        logger.warning("%s run on %s/%s failed: %s", pipeline, public_id, target, exc)
        outcome = {"status": "failed", "error": describe(exc)}
        raise
    else:
        outcome = {"status": "done"}
        return result
    finally:
        outcome |= {
            "finished_at": datetime.now(UTC).isoformat(),
            "ms": round((time.monotonic() - started) * 1000),
        }
        where = await _update(row_id, outcome)
        if where:
            await realtime_hub.office_event(
                where[0], {"type": "pipeline.updated", "report_id": where[1]}
            )


def run_status(row: ReportHistory, now: datetime | None = None) -> dict[str, Any]:
    meta = dict(row.event_metadata)
    started = datetime.fromisoformat(meta["started_at"])
    if meta.get("status") == "running" and (now or datetime.now(UTC)) - started > STALE_AFTER:
        meta |= {"status": "failed", "error": "Stopped without finishing (the server restarted?)."}
    return meta
