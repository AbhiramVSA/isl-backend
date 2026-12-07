"""What each processing pipeline did on a report, what failed and why, and running it again;
plus the dashboard over all of it: totals, every job, and the distress heard in caller audio."""

import asyncio
import time
from collections import Counter
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.mobile import OPEN_STATUSES, claim_held_audio
from app.api.officer_reports import authorize, latest_location_of, report_videos
from app.api.transcription import LIVE_RECORDING, SIGN_PIPELINE, transcribe_report_video
from app.core.config import settings
from app.core.permissions import Permission
from app.db import get_db
from app.dependencies import Principal, audit, require_officer, require_permission
from app.models import Office, Priority, Report, ReportHistory, ReportStatus, User
from app.services import audio_analysis, fcm, pipelines, voice_settings
from app.services.mobile_reports import new_reference_code, utc
from app.services.realtime import realtime_hub
from app.services.reports import get_report, history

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


def _in_scope(query: Select, principal: Principal) -> Select:
    """Global roles see every office; everyone else the offices they belong to."""
    if principal.global_scope:
        return query
    return query.where(Report.office_id.in_(principal.member_office_ids))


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
    scoring = voice_settings.current().audio_analysis_enabled
    if pipeline == audio_analysis.PIPELINE and not scoring:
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
    query = _in_scope(query, principal)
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


# --- dashboard --------------------------------------------------------------

AUDIO_TYPES = {
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
}
MAX_TEST_AUDIO_BYTES = 10 * 1024 * 1024
HEALTH_TIMEOUT_SECONDS = 3.0
TOP_ITEMS = 8
TOP_MIN_SCORE = 0.1  # below this the models are only guessing


class PipelineTotals(BaseModel):
    """Counted over all time, except the `_24h` fields. Each attempt counts as a run."""

    total_runs: int
    done: int
    failed: int
    running: int
    success_rate: float  # 0-100, of finished runs; 100 before any run finishes
    avg_ms: int | None  # of successful runs
    audio_clips: int
    audio_analyzed: int
    distress_alerts: int  # reports whose audio raised an alert
    sign_transcriptions: int
    runs_24h: int
    distress_24h: int


class PipelineBreakdown(BaseModel):
    total: int = 0
    done: int = 0
    failed: int = 0
    running: int = 0
    avg_ms: int | None = None


class TimelineBucket(BaseModel):
    bucket: datetime  # start of the hour or day, UTC
    audio_runs: int = 0
    sign_runs: int = 0
    failed: int = 0
    distress_alerts: int = 0


class TopLabel(BaseModel):
    label: str
    count: int
    max_score: float


class TopKeyword(BaseModel):
    keyword: str
    count: int


class PipelineConfig(BaseModel):
    """The voice detection settings in force."""

    model_config = ConfigDict(from_attributes=True)

    audio_analysis_enabled: bool
    audio_scream_threshold: float
    audio_fear_threshold: float
    audio_distress_threshold: float


class ServiceHealth(BaseModel):
    reachable: bool
    audio_status: str  # ready | cold | degraded | unavailable
    device: str | None = None
    models: dict[str, Any] = {}
    last_inference_ms: float | None = None
    sign_model_loaded: bool = False
    error: str | None = None


class PipelineOverview(BaseModel):
    days: int  # the window `timeline` and the `top_` lists cover
    totals: PipelineTotals
    by_pipeline: dict[str, PipelineBreakdown]
    timeline: list[TimelineBucket]
    top_sounds: list[TopLabel]
    top_emotions: list[TopLabel]
    top_keywords: list[TopKeyword]
    config: PipelineConfig
    service_health: ServiceHealth


async def _health_json(client: httpx.AsyncClient, path: str) -> tuple[dict[str, Any], str | None]:
    """(body, error). An older service answers unknown paths with its web page, not JSON."""
    try:
        response = await client.get(settings.isl_recognition_url.rstrip("/") + path)
        response.raise_for_status()
        body = response.json()
        return (body, None) if isinstance(body, dict) else ({}, f"{path} gave no status.")
    except ValueError:
        return {}, f"{path} gave no status."
    except Exception as exc:
        return {}, pipelines.describe(exc)


async def service_health() -> ServiceHealth:
    async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT_SECONDS) as client:
        (sign, sign_error), (audio, audio_error) = await asyncio.gather(
            _health_json(client, "/api/health"), _health_json(client, "/api/audio/health")
        )
    models = sign.get("models")
    sign_models = models.values() if isinstance(models, dict) else ()
    audio_models = audio.get("models")
    inference_ms = audio.get("last_inference_ms")
    return ServiceHealth(
        reachable=bool(sign or audio),
        audio_status=str(audio.get("status") or "unavailable"),
        device=str(audio.get("device") or sign.get("device") or "") or None,
        models=audio_models if isinstance(audio_models, dict) else {},
        last_inference_ms=inference_ms if isinstance(inference_ms, int | float) else None,
        sign_model_loaded=any(isinstance(m, dict) and bool(m.get("loaded")) for m in sign_models),
        error=sign_error or audio_error,
    )


def _run_state(row: Any = ReportHistory) -> Any:
    """pipelines.run_status in SQL: a run left "running" too long counts as failed."""
    state = row.event_metadata["status"].as_string()
    stale = row.created_at < datetime.now(UTC) - pipelines.STALE_AFTER
    return case((and_(state == "running", stale), "failed"), else_=state)


def _scores(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    return {str(k): float(v) for k, v in value.items() if isinstance(v, int | float)}


def _top(scores: list[dict[str, float]]) -> list[TopLabel]:
    """How many clips each label leads, and its highest score. The models score every label on
    every clip, so counting mentions would only count clips."""
    count: Counter[str] = Counter()
    best: dict[str, float] = {}
    for clip in scores:
        label = max(clip, key=clip.__getitem__, default="")
        if clip.get(label, 0.0) >= TOP_MIN_SCORE:
            count[label] += 1
            best[label] = max(best.get(label, 0.0), clip[label])
    return [
        TopLabel(label=label, count=n, max_score=round(best[label], 3))
        for label, n in count.most_common(TOP_ITEMS)
    ]


def _empty_timeline(now: datetime, days: int) -> dict[datetime, TimelineBucket]:
    """24 hourly buckets for one day, otherwise one per day. The last one is still filling."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    step, last, size = (
        (timedelta(hours=1), hour, 24)
        if days == 1
        else (timedelta(days=1), hour.replace(hour=0), days)
    )
    starts = [last - step * back for back in reversed(range(size))]
    return {start: TimelineBucket(bucket=start) for start in starts}


@router.get(
    "/pipelines/overview",
    response_model=PipelineOverview,
    summary="Processing totals, trends and recognition service health",
)
async def pipelines_overview(
    days: int = Query(7, ge=1, le=90),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> PipelineOverview:
    health = await service_health()
    now = datetime.now(UTC)
    day_ago = now - timedelta(days=1)
    event, meta, created = (
        ReportHistory.event,
        ReportHistory.event_metadata,
        ReportHistory.created_at,
    )
    pipeline = meta["pipeline"].as_string()
    state = _run_state()

    def scoped(*columns: Any) -> Select:
        joined = select(*columns).join_from(
            ReportHistory, Report, Report.id == ReportHistory.report_id
        )
        return _in_scope(joined, principal)

    # Runs, all time.
    by_pipeline = {name: PipelineBreakdown() for name in PIPELINE_NAMES}
    done_ms = 0.0
    runs = await db.execute(
        scoped(pipeline, state, func.count(), func.sum(meta["ms"].as_float()))
        .where(event == pipelines.EVENT, pipeline.in_(PIPELINE_NAMES))
        .group_by(pipeline, state)
    )
    for name, run_state, count, ms in runs.all():
        part = by_pipeline[name]
        part.total += count
        if run_state == "done":
            part.done = count
            part.avg_ms = round((ms or 0) / count)
            done_ms += ms or 0
        elif run_state == "running":
            part.running = count
        else:
            part.failed += count
    parts = by_pipeline.values()
    done, failed = sum(p.done for p in parts), sum(p.failed for p in parts)

    # Everything else that is only a count.
    def count_if(*conditions: Any) -> Any:
        return func.count(case((and_(*conditions), 1)))

    clips, analyzed, alerts, alerts_24h, signs, runs_24h = (
        await db.execute(
            scoped(
                count_if(event == "AUDIO_ADDED"),
                count_if(event == "AUDIO_ADDED", meta["analysis"].as_string().is_not(None)),
                count_if(event == "AUDIO_DISTRESS"),
                count_if(event == "AUDIO_DISTRESS", created >= day_ago),
                count_if(event == "SIGN_TRANSCRIBED"),
                count_if(
                    event == pipelines.EVENT, pipeline.in_(PIPELINE_NAMES), created >= day_ago
                ),
            ).where(
                event.in_([pipelines.EVENT, "AUDIO_ADDED", "AUDIO_DISTRESS", "SIGN_TRANSCRIBED"])
            )
        )
    ).one()

    # The chosen window.
    timeline = _empty_timeline(now, days)
    since = next(iter(timeline))
    recent = await db.execute(
        scoped(created, event, pipeline, state).where(
            event.in_([pipelines.EVENT, "AUDIO_DISTRESS"]), created >= since
        )
    )
    for at, kind, name, run_state in recent.all():
        start = utc(at).replace(minute=0, second=0, microsecond=0)
        bucket = timeline.get(start if days == 1 else start.replace(hour=0))
        if bucket is None:
            continue
        if kind == "AUDIO_DISTRESS":
            bucket.distress_alerts += 1
            continue
        if name == audio_analysis.PIPELINE:
            bucket.audio_runs += 1
        elif name == SIGN_PIPELINE:
            bucket.sign_runs += 1
        else:
            continue
        bucket.failed += run_state == "failed"

    analyses = [
        row["analysis"]
        for row in (
            await db.scalars(scoped(meta).where(event == "AUDIO_ADDED", created >= since))
        ).all()
        if row.get("analysis")
    ]
    keywords = Counter(word for a in analyses for word in a.get("keywords") or [])

    return PipelineOverview(
        days=days,
        totals=PipelineTotals(
            total_runs=sum(p.total for p in parts),
            done=done,
            failed=failed,
            running=sum(p.running for p in parts),
            success_rate=round(100 * done / (done + failed), 1) if done + failed else 100.0,
            avg_ms=round(done_ms / done) if done else None,
            audio_clips=clips,
            audio_analyzed=analyzed,
            distress_alerts=alerts,
            sign_transcriptions=signs,
            runs_24h=runs_24h,
            distress_24h=alerts_24h,
        ),
        by_pipeline=by_pipeline,
        timeline=list(timeline.values()),
        top_sounds=_top([_scores(a.get("sounds")) for a in analyses]),
        top_emotions=_top([_scores(a.get("emotion")) for a in analyses]),
        top_keywords=[
            TopKeyword(keyword=word, count=n) for word, n in keywords.most_common(TOP_ITEMS)
        ],
        config=PipelineConfig.model_validate(voice_settings.current()),
        service_health=health,
    )


class DashboardJob(FailedJob):
    distress_level: str | None = None
    distress_score: float | None = None


class JobPage(BaseModel):
    items: list[DashboardJob]
    total: int


def _flagged(row: Any) -> Any:
    """Whether a clip's stored analysis crossed any distress threshold."""
    return or_(
        *(
            row.event_metadata[("analysis", "distress", flag)].as_boolean().is_(True)
            for flag in audio_analysis.DISTRESS_FLAGS
        )
    )


@router.get(
    "/pipelines/jobs",
    response_model=JobPage,
    summary="Every processing job, newest first",
)
async def list_jobs(
    status_filter: Literal["all", "running", "done", "failed"] = Query("all", alias="status"),
    pipeline: Literal["all", "audio", "sign"] = "all",
    distress_only: bool = False,
    q: str = Query("", max_length=200),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> JobPage:
    """One item per clip or video: its latest run, and how many attempts it took."""
    meta = ReportHistory.event_metadata
    name, target = meta["pipeline"].as_string(), meta["target"].as_string()
    latest = (
        select(
            func.max(ReportHistory.id).label("id"),
            func.count().label("attempts"),
            ReportHistory.report_id,
            name.label("pipeline"),
            target.label("target"),
        )
        .where(ReportHistory.event == pipelines.EVENT, name.in_(PIPELINE_NAMES))
        .group_by(ReportHistory.report_id, name, target)
        .subquery()
    )
    # What each job produced: the clip with its analysis, or the newest transcription.
    kind = case(
        (ReportHistory.event == "AUDIO_ADDED", audio_analysis.PIPELINE), else_=SIGN_PIPELINE
    )
    produced_by = case(
        (ReportHistory.event == "AUDIO_ADDED", meta["key"].as_string()),
        else_=func.coalesce(meta["video"].as_string(), LIVE_RECORDING),
    )
    output = (
        select(
            func.max(ReportHistory.id).label("id"),
            ReportHistory.report_id,
            kind.label("pipeline"),
            produced_by.label("target"),
        )
        .where(ReportHistory.event.in_(["AUDIO_ADDED", "SIGN_TRANSCRIBED"]))
        .group_by(ReportHistory.report_id, kind, produced_by)
        .subquery()
    )
    run, result = aliased(ReportHistory), aliased(ReportHistory)
    query = _in_scope(
        select(run, result, Report, latest.c.attempts)
        .select_from(latest)
        .join(run, run.id == latest.c.id)
        .join(Report, Report.id == run.report_id)
        .outerjoin(
            output,
            and_(
                output.c.report_id == latest.c.report_id,
                output.c.pipeline == latest.c.pipeline,
                output.c.target == latest.c.target,
            ),
        )
        .outerjoin(result, result.id == output.c.id),
        principal,
    )
    if status_filter != "all":
        query = query.where(_run_state(run) == status_filter)
    if pipeline != "all":
        query = query.where(latest.c.pipeline == pipeline)
    if distress_only:
        query = query.where(_flagged(result))
    if term := q.strip():
        query = query.where(
            or_(
                *(
                    column.icontains(term, autoescape=True)
                    for column in (
                        Report.reference_code,
                        Report.title,
                        run.event_metadata["error"].as_string(),
                        result.event_metadata["transcript"].as_string(),
                        result.event_metadata[("analysis", "transcript")].as_string(),
                    )
                )
            )
        )
    total = await db.scalar(
        select(func.count()).select_from(query.with_only_columns(run.id).subquery())
    )
    rows = await db.execute(query.order_by(run.id.desc()).limit(limit).offset(offset))
    return JobPage(total=total or 0, items=[_dashboard_job(*row) for row in rows.all()])


def _dashboard_job(
    run_row: ReportHistory, result: ReportHistory | None, report: Report, attempts: int
) -> DashboardJob:
    run = pipelines.run_status(run_row)
    is_audio = run["pipeline"] == audio_analysis.PIPELINE
    output = result.event_metadata if result else {}
    analysis = output.get("analysis") if is_audio else None
    if is_audio:
        summary = _audio_summary(analysis)
    else:
        summary = (output.get("transcript") or "No signs recognised") if result else None
    return DashboardJob(
        pipeline=run["pipeline"],
        name=PIPELINE_NAMES[run["pipeline"]],
        target=run["target"],
        label="Audio clip" if is_audio else _video_label(run["target"]),
        status=run["status"],
        error=run.get("error") if run["status"] == "failed" else None,
        started_at=run.get("started_at"),
        finished_at=run.get("finished_at"),
        ms=run.get("ms"),
        attempts=attempts,
        summary=summary,
        report_id=report.public_id,
        reference_code=report.reference_code,
        report_title=report.title,
        distress_level=audio_analysis.distress_level(analysis) if analysis else None,
        distress_score=analysis.get("distress_score") if analysis else None,
    )


class VoiceAlert(BaseModel):
    history_id: int  # plays at /officer/reports/{report_id}/audio/{history_id}
    report_id: str
    reference_code: str | None
    report_title: str | None
    report_priority: str
    report_status: str
    office_name: str
    recorded_at: datetime
    scream: float
    fear: float
    distress: dict[str, bool]
    # Null on clips scored before the service sent a combined score.
    distress_score: float | None
    distress_level: str
    triggers: list[str]
    keywords: list[str]
    language: str | None
    transcript: str
    sounds: dict[str, float]
    emotion: dict[str, float]
    seconds: float | None
    speech_ratio: float | None
    peak_db: float | None
    windows: list[dict[str, Any]]
    # This clip is the one that raised the report's priority.
    priority_escalated: bool


@router.get(
    "/voice/alerts",
    response_model=list[VoiceAlert],
    summary="Scored caller audio, newest first",
)
async def voice_alerts(
    distress_only: bool = True,
    level: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[VoiceAlert]:
    meta = ReportHistory.event_metadata
    flagged = _flagged(ReportHistory)
    query = _in_scope(
        select(ReportHistory, Report, Office.name)
        .join_from(ReportHistory, Report, Report.id == ReportHistory.report_id)
        .join(Office, Office.id == Report.office_id)
        .where(ReportHistory.event == "AUDIO_ADDED", meta["analysis"].as_string().is_not(None)),
        principal,
    )
    if distress_only:
        query = query.where(flagged)
    if level:
        # The same fallback as audio_analysis.distress_level.
        stored = meta[("analysis", "distress_level")].as_string()
        fallback = case((flagged, "elevated"), else_="none")
        query = query.where(func.coalesce(stored, fallback) == level.lower())
    rows = (await db.execute(query.order_by(ReportHistory.id.desc()).limit(limit))).all()

    raised = await db.scalars(
        select(ReportHistory).where(
            ReportHistory.event == "AUDIO_DISTRESS",
            ReportHistory.report_id.in_({report.id for _, report, _ in rows}),
        )
    )
    escalated = {
        (r.report_id, r.event_metadata.get("key"))
        for r in raised.all()
        if r.event_metadata.get("old") != r.event_metadata.get("new")
    }
    return [
        _voice_alert(row, report, office, (report.id, row.event_metadata["key"]) in escalated)
        for row, report, office in rows
    ]


def _voice_alert(row: ReportHistory, report: Report, office: str, escalated: bool) -> VoiceAlert:
    analysis = row.event_metadata["analysis"]
    return VoiceAlert(
        history_id=row.id,
        report_id=report.public_id,
        reference_code=report.reference_code,
        report_title=report.title,
        report_priority=report.priority.value,
        report_status=report.status.value,
        office_name=office,
        recorded_at=row.event_metadata.get("recorded_at") or utc(row.created_at),
        scream=analysis.get("scream") or 0,
        fear=analysis.get("fear") or 0,
        distress=analysis.get("distress") or {},
        distress_score=analysis.get("distress_score"),
        distress_level=audio_analysis.distress_level(analysis),
        triggers=analysis.get("triggers") or [],
        keywords=analysis.get("keywords") or [],
        language=analysis.get("language"),
        transcript=analysis.get("transcript") or "",
        sounds=_scores(analysis.get("sounds")),
        emotion=_scores(analysis.get("emotion")),
        seconds=analysis.get("seconds"),
        speech_ratio=analysis.get("speech_ratio"),
        peak_db=analysis.get("peak_db"),
        windows=analysis.get("windows") or [],
        priority_escalated=escalated,
    )


class AmbientAlert(BaseModel):
    """Critical distress heard on the phone of a caller who has no open report."""

    key: str
    user_id: int
    detected_at: datetime
    distress_level: str
    distress_score: float | None
    scream: float | None
    fear: float | None
    keywords: list[str]
    transcript: str
    # The caller's last report, whose office gets the alert. Null when every office does.
    last_report_id: str | None
    last_reference_code: str | None
    reporter_name: str | None
    reporter_phone: str | None
    safety_needs: list[str]
    has_audio: bool


def _in_ambient_scope(alert: dict[str, Any], principal: Principal) -> bool:
    return (
        principal.global_scope
        or alert["office_id"] is None
        or alert["office_id"] in principal.member_office_ids
    )


def _active_ambient(key: str, principal: Principal) -> dict[str, Any]:
    """The alert `key` names, if this officer may see it. Files are only ever opened by the key
    stored on the alert, never by the one in the URL."""
    if audio_analysis.AMBIENT_KEY.fullmatch(key):
        for alert in audio_analysis.ambient_alerts():
            if alert["key"] == key and _in_ambient_scope(alert, principal):
                return alert
    raise HTTPException(status_code=404, detail="This alert was already handled or has expired.")


@router.get(
    "/voice/ambient-alerts",
    response_model=list[AmbientAlert],
    summary="Critical distress in the last hour that is not on a report, newest first",
)
async def ambient_alerts(
    principal: Principal = Depends(require_officer), db: AsyncSession = Depends(get_db)
) -> list[AmbientAlert]:
    alerts = [a for a in audio_analysis.ambient_alerts() if _in_ambient_scope(a, principal)]
    if not alerts:
        return []
    rows = await db.scalars(select(User).where(User.id.in_({a["user_id"] for a in alerts})))
    callers = {user.id: user for user in rows.all()}
    return [_ambient_out(alert, callers.get(alert["user_id"])) for alert in alerts]


def _ambient_out(alert: dict[str, Any], caller: User | None) -> AmbientAlert:
    profile = (caller.safety_profile if caller else None) or {}
    return AmbientAlert(
        **alert,
        reporter_name=caller.name if caller else None,
        reporter_phone=caller.phone if caller else None,
        safety_needs=profile.get("needs") or [],
        has_audio=audio_analysis.held_clip(alert["user_id"], alert["key"]).is_file(),
    )


@router.get("/voice/ambient-alerts/{key}/audio", summary="The clip behind an ambient alert")
async def ambient_audio(
    key: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    alert = _active_ambient(key, principal)
    path = audio_analysis.held_clip(alert["user_id"], alert["key"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="This clip is no longer on the server.")
    db.add(
        audit(principal, "AUDIO_PLAYED", "AMBIENT_ALERT", alert["key"], {"user": alert["user_id"]})
    )
    await db.commit()
    return FileResponse(path, media_type="audio/mp4")


@router.post(
    "/voice/ambient-alerts/{key}/dismiss", summary="Close an ambient alert, no case needed"
)
async def dismiss_ambient_alert(
    key: str,
    principal: Principal = Depends(require_permission(Permission.REPORTS_RESPOND)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    alert = _active_ambient(key, principal)
    audio_analysis.forget_ambient({alert["key"]})
    try:
        db.add(
            audit(
                principal,
                "AMBIENT_ALERT_DISMISSED",
                "AMBIENT_ALERT",
                alert["key"],
                {"user": alert["user_id"], "transcript": alert["transcript"]},
            )
        )
        await db.commit()
    except BaseException:  # nobody may drop an alert without a trace
        audio_analysis.restore_ambient([alert])
        raise
    audio_analysis.mark_dismissed(alert)
    await realtime_hub.staff_event({"type": "voice.ambient_updated"})
    return {"status": "dismissed"}


class OpenedReport(BaseModel):
    report_id: str
    reference_code: str


@router.post(
    "/voice/ambient-alerts/{key}/open-report",
    response_model=OpenedReport,
    status_code=status.HTTP_201_CREATED,
    summary="Open a critical case for the caller behind an ambient alert",
)
async def open_ambient_report(
    key: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_permission(Permission.REPORTS_RESPOND)),
    db: AsyncSession = Depends(get_db),
) -> OpenedReport:
    alert = _active_ambient(key, principal)
    # All of this caller's alerts: a second one must not become a second case.
    taken = audio_analysis.take_ambient(alert["user_id"])
    try:
        report, unscored = await _report_from_ambient(db, principal, alert, taken)
        await db.commit()
    except BaseException:
        audio_analysis.restore_ambient(taken)
        raise

    event = {"type": "report.created", "report_id": report.public_id}
    await realtime_hub.office_event(report.office_id, event)
    await realtime_hub.staff_event({"type": "voice.ambient_updated"})
    background.add_task(
        fcm.notify_caller,
        report,
        # The caller may be hiding from an attacker: silent channel, discreet wording.
        "Equal update",
        "Help is being arranged. Open Equal when it is safe to check updates.",
        "report_status",
        channel_id=fcm.SILENT_UPDATES,
        high_priority=False,
    )
    background.add_task(
        fcm.notify_office_officers,
        report.office_id,
        f"New {report.severity} report",
        f"{report.reference_code}: {report.title}",
        {"type": "new_report", "report_id": report.public_id},
        duty=("on_duty", "break"),
        channel_id=fcm.EMERGENCY_ALERTS,
    )
    for clip in unscored:
        background.add_task(audio_analysis.analyze_audio, report.public_id, clip)
    return OpenedReport(report_id=report.public_id, reference_code=report.reference_code or "")


async def _ambient_place(
    db: AsyncSession, principal: Principal, last_report_id: str | None
) -> dict[str, Any]:
    """Office and position for a caller who sent neither. The label says how far to trust it, and
    the report is not geocoded: a street address would be shown in place of that warning."""
    last = None
    if last_report_id:
        last = await db.scalar(select(Report).where(Report.public_id == last_report_id))
    if last:
        seen = await latest_location_of(db, last.id)
        at = utc(seen.recorded_at if seen else last.created_at)
        source = f"report {last.reference_code or last.public_id[:8]}"
        return {
            "office_id": last.office_id,
            "initial_latitude": seen.latitude if seen else last.initial_latitude,
            "initial_longitude": seen.longitude if seen else last.initial_longitude,
            "location_accuracy": seen.accuracy if seen else last.location_accuracy,
            "location_label": f"Last known position, {at:%d %b %Y}, from {source}. May have moved.",
        }
    active = select(Office).where(Office.active.is_(True)).order_by(Office.id).limit(1)
    if principal.member_office_ids:
        active = active.where(Office.id == principal.member_office_ids[0])
    office = await db.scalar(active)
    if office is None:
        raise HTTPException(status_code=503, detail="No response office is currently available")
    return {
        "office_id": office.id,
        "initial_latitude": office.latitude,
        "initial_longitude": office.longitude,
        "location_label": f"Location unknown. The map shows {office.name} instead.",
    }


async def _report_from_ambient(
    db: AsyncSession, principal: Principal, alert: dict[str, Any], taken: list[dict[str, Any]]
) -> tuple[Report, list[str]]:
    """The new case, and which of its clips still need scoring. The caller commits."""
    caller = await db.get(User, alert["user_id"])
    if caller is None:
        raise HTTPException(status_code=404, detail="This caller's account no longer exists.")
    already = await db.scalar(
        select(Report)
        .where(Report.user_id == caller.id, Report.status.in_(OPEN_STATUSES))
        .order_by(Report.created_at.desc())
        .limit(1)
    )
    if already:
        name = already.reference_code or already.public_id[:8]
        raise HTTPException(
            status_code=409, detail=f"This caller already has an open report: {name}."
        )

    heard = f" Heard: “{alert['transcript']}”." if alert["transcript"] else ""
    report = Report(
        user_id=caller.id,
        category="Unknown",
        title="Distress heard on phone",
        description=(
            # Shown in the caller's app too.
            f"Opened by an officer, not filed in the app: the phone picked up critical distress.{heard}"
        ),
        priority=Priority.CRITICAL,
        severity="Critical",
        status=ReportStatus.NEW,
        reference_code=new_reference_code(),
        reporter_name=caller.name,
        source="ambient_audio",
        **await _ambient_place(db, principal, alert["last_report_id"]),
    )
    db.add(report)
    await db.flush()
    actor = (principal.role.value, principal.account.id)
    opened_by = principal.officer.name if principal.officer else principal.account.email
    db.add(
        history(
            report,
            "REPORT_CREATED",
            *actor,
            metadata={"source": report.source, "opened_by": opened_by, "key": alert["key"]},
        )
    )
    claimed = await claim_held_audio(
        db, report, caller.id, caller.account_id, only={item["key"] for item in taken}
    )
    if claimed.event is None:
        # The clip or its scores are gone; the alert still knows what was heard.
        details = ("scream", "fear", "distress_level", "distress_score", "keywords", "transcript")
        db.add(
            history(
                report,
                "AUDIO_DISTRESS",
                "SYSTEM",
                None,
                metadata={
                    "key": alert["key"],
                    "old": report.priority.value,
                    "new": report.priority.value,
                    **{name: alert[name] for name in details},
                },
            )
        )
    db.add(
        audit(
            principal,
            "AMBIENT_ALERT_OPENED_REPORT",
            "REPORT",
            report.public_id,
            {"alert": alert["key"], "user": caller.id},
        )
    )
    return report, claimed.unscored


Threshold = Annotated[
    float, Field(ge=voice_settings.MIN_THRESHOLD, le=voice_settings.MAX_THRESHOLD)
]


class VoiceConfigUpdate(BaseModel):
    """Only the fields sent are changed."""

    model_config = ConfigDict(extra="forbid")

    audio_analysis_enabled: bool | None = None
    audio_scream_threshold: Threshold | None = None
    audio_fear_threshold: Threshold | None = None
    audio_distress_threshold: Threshold | None = None


@router.get(
    "/voice/config", response_model=PipelineConfig, summary="Voice detection settings in force"
)
async def voice_config(_principal: Principal = Depends(require_officer)) -> PipelineConfig:
    return PipelineConfig.model_validate(voice_settings.current())


@router.patch(
    "/voice/config", response_model=PipelineConfig, summary="Change voice detection settings"
)
async def update_voice_config(
    payload: VoiceConfigUpdate,
    principal: Principal = Depends(require_permission(Permission.OFFICES_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> PipelineConfig:
    """Applies to clips scored from now on; scores already stored keep their flags."""
    changes = voice_settings.changes_from(payload.model_dump(exclude_none=True))
    if changes:
        db.add(audit(principal, "VOICE_CONFIG_UPDATED", "SYSTEM_SETTING", "voice", changes))
        await voice_settings.save(
            db, {name: change["new"] for name, change in changes.items()}, principal.account.id
        )
        await realtime_hub.staff_event({"type": "pipeline.updated"})
    return PipelineConfig.model_validate(voice_settings.current())


class VoiceTest(BaseModel):
    analysis: dict[str, Any]
    distress: dict[str, bool]
    latency_ms: int


@router.post("/voice/test", response_model=VoiceTest, summary="Score one clip without saving it")
async def test_voice(
    file: UploadFile = File(...), _principal: Principal = Depends(require_officer)
) -> VoiceTest:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in AUDIO_TYPES:
        raise HTTPException(status_code=415, detail="Upload an M4A, WAV, MP3, WebM or OGG clip.")
    data = await file.read(MAX_TEST_AUDIO_BYTES + 1)
    if len(data) > MAX_TEST_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Send a clip under 10 MB.")
    if not data:
        raise HTTPException(status_code=422, detail="That clip is empty.")
    started = time.monotonic()
    try:
        analysis = await audio_analysis.analyze_audio_bytes(
            data, f"test{suffix}", AUDIO_TYPES[suffix]
        )
    except httpx.HTTPStatusError as exc:
        # A 400 is about the clip itself; anything else is the service's trouble.
        code = 422 if exc.response.status_code == 400 else 502
        raise HTTPException(status_code=code, detail=pipelines.describe(exc)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=pipelines.describe(exc)) from exc
    return VoiceTest(
        analysis=analysis,
        distress=audio_analysis.distress(analysis),
        latency_ms=round((time.monotonic() - started) * 1000),
    )
