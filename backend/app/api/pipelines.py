"""What each processing pipeline did on a report, what failed and why, and running it again."""

from contextlib import suppress
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.officer_reports import authorize, report_videos
from app.api.transcription import LIVE_RECORDING, SIGN_PIPELINE, transcribe_report_video
from app.core.config import settings
from app.core.permissions import Permission
from app.db import get_db
from app.dependencies import Principal, audit, require_officer, require_permission
from app.models import Report, ReportHistory
from app.services import audio_analysis, pipelines
from app.services.reports import get_report

router = APIRouter(prefix="/officer", tags=["Processing"])

Pipeline = Literal["audio", "sign"]
PIPELINE_NAMES = {audio_analysis.PIPELINE: "Audio scoring", SIGN_PIPELINE: "Sign transcription"}


class PipelineJob(BaseModel):
    pipeline: Pipeline
    name: str
    target: str
    label: str
    status: Literal["not_run", "running", "done", "failed"]
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    ms: int | None = None
    attempts: int = 0
    summary: str | None = None
    # When the clip or video itself was recorded.
    created_at: datetime | None = None


class FailedJob(PipelineJob):
    report_id: str
    reference_code: str | None
    report_title: str | None


def _latest_runs(rows: list[ReportHistory]) -> dict[tuple[str, str], tuple[dict[str, Any], int]]:
    """(pipeline, target) -> (latest run, number of attempts). Rows must be in id order."""
    out: dict[tuple[str, str], tuple[dict[str, Any], int]] = {}
    for row in rows:
        key = (row.event_metadata.get("pipeline", ""), row.event_metadata.get("target", ""))
        out[key] = (pipelines.run_status(row), out.get(key, ({}, 0))[1] + 1)
    return out


def _job(
    pipeline: str,
    target: str,
    label: str,
    runs,
    has_result: bool,
    summary: str | None,
    created_at: datetime | str | None,
):
    run, attempts = runs.get((pipeline, target), ({}, 0))
    state = run.get("status") or ("done" if has_result else "not_run")
    return PipelineJob(
        pipeline=pipeline,
        name=PIPELINE_NAMES[pipeline],
        target=target,
        label=label,
        status=state,
        error=run.get("error") if state == "failed" else None,
        started_at=run.get("started_at"),
        finished_at=run.get("finished_at"),
        ms=run.get("ms"),
        attempts=attempts,
        summary=summary,
        created_at=created_at,
    )


def _audio_summary(analysis: dict[str, Any] | None) -> str | None:
    if not analysis:
        return None
    parts = [f"Scream {analysis.get('scream', 0):.0%}", f"fear {analysis.get('fear', 0):.0%}"]
    if analysis.get("transcript"):
        parts.append(f"“{analysis['transcript']}”")
    return " · ".join(parts)


async def report_jobs(db: AsyncSession, principal: Principal, report: Report) -> list[PipelineJob]:
    rows = (
        await db.scalars(
            select(ReportHistory)
            .where(
                ReportHistory.report_id == report.id,
                ReportHistory.event.in_([pipelines.EVENT, "AUDIO_ADDED", "SIGN_TRANSCRIBED"]),
            )
            .order_by(ReportHistory.id)
        )
    ).all()
    runs = _latest_runs([r for r in rows if r.event == pipelines.EVENT])
    jobs: list[PipelineJob] = []

    transcripts: dict[str, str] = {}
    for row in rows:
        if row.event == "SIGN_TRANSCRIBED":
            # Rows from before runs were tracked carry no video id; they were the live recording.
            video = row.event_metadata.get("video", LIVE_RECORDING)
            transcripts[video] = row.event_metadata.get("transcript") or "No signs recognised"
    for video in await report_videos(report.public_id, principal, db):
        jobs.append(
            _job(
                SIGN_PIPELINE,
                video.id,
                video.label,
                runs,
                video.id in transcripts,
                transcripts.get(video.id),
                video.created_at,
            )
        )

    for row in rows:
        if row.event == "AUDIO_ADDED":
            analysis = row.event_metadata.get("analysis")
            jobs.append(
                _job(
                    audio_analysis.PIPELINE,
                    row.event_metadata["key"],
                    "Audio clip from the caller's phone",
                    runs,
                    analysis is not None,
                    _audio_summary(analysis),
                    row.event_metadata.get("recorded_at") or row.created_at,
                )
            )
    return jobs


@router.get(
    "/reports/{public_id}/pipelines",
    response_model=list[PipelineJob],
    summary="Processing status of every clip and video on a report",
)
async def list_report_jobs(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[PipelineJob]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    return await report_jobs(db, principal, report)


@router.post(
    "/reports/{public_id}/pipelines/{pipeline}/{target}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run one pipeline again on one clip or video",
)
async def rerun_job(
    public_id: str,
    pipeline: Pipeline,
    target: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_permission(Permission.REPORTS_RESPOND)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    job = next(
        (
            j
            for j in await report_jobs(db, principal, report)
            if j.pipeline == pipeline and j.target == target
        ),
        None,
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Nothing to process with that id.")
    if job.status == "running":
        raise HTTPException(status_code=409, detail="This is already running.")
    if pipeline == audio_analysis.PIPELINE and not settings.audio_analysis_enabled:
        raise HTTPException(status_code=409, detail="Audio scoring is turned off on this server.")

    actor = (principal.role.value, principal.account.id)
    db.add(
        audit(
            principal,
            "PIPELINE_RERUN",
            "REPORT",
            public_id,
            {"pipeline": pipeline, "target": target},
        )
    )
    await db.commit()
    if pipeline == audio_analysis.PIPELINE:
        background.add_task(audio_analysis.analyze_audio, public_id, target, actor)
    else:
        background.add_task(_transcribe_quietly, public_id, target, actor)
    return {"status": "queued"}


async def _transcribe_quietly(public_id: str, target: str, actor: tuple[str, int | None]) -> None:
    with suppress(Exception):  # recorded on its PIPELINE_RUN row
        await transcribe_report_video(public_id, target, actor)


@router.get(
    "/pipelines/failed",
    response_model=list[FailedJob],
    summary="Runs whose latest attempt failed, across the officer's reports",
)
async def failed_jobs(
    limit: int = 100,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[FailedJob]:
    query = (
        select(ReportHistory, Report)
        .join(Report, Report.id == ReportHistory.report_id)
        .where(ReportHistory.event == pipelines.EVENT)
        .order_by(ReportHistory.id.desc())
        .limit(2000)
    )
    if not principal.global_scope:
        query = query.where(Report.office_id.in_(principal.member_office_ids))
    latest: dict[tuple[int, str, str], tuple[ReportHistory, Report, int]] = {}
    for row, report in (await db.execute(query)).all():
        key = (
            report.id,
            row.event_metadata.get("pipeline", ""),
            row.event_metadata.get("target", ""),
        )
        seen = latest.get(key)
        latest[key] = (seen[0], seen[1], seen[2] + 1) if seen else (row, report, 1)

    out: list[FailedJob] = []
    for row, report, attempts in latest.values():
        run = pipelines.run_status(row)
        if run.get("status") != "failed":
            continue
        pipeline = run.get("pipeline", "")
        if pipeline not in PIPELINE_NAMES:
            continue
        target = run.get("target", "")
        out.append(
            FailedJob(
                pipeline=pipeline,
                name=PIPELINE_NAMES[pipeline],
                target=target,
                label="Audio clip" if pipeline == audio_analysis.PIPELINE else _video_label(target),
                status="failed",
                error=run.get("error"),
                started_at=run.get("started_at"),
                finished_at=run.get("finished_at"),
                ms=run.get("ms"),
                attempts=attempts,
                report_id=report.public_id,
                reference_code=report.reference_code,
                report_title=report.title,
            )
        )
        if len(out) >= limit:
            break
    return out


def _video_label(target: str) -> str:
    return "Emergency live-video recording" if target == LIVE_RECORDING else "Signing video"
