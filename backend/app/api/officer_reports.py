from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.permissions import Permission
from app.db import get_db
from app.dependencies import Principal, audit, require_officer
from app.models import (
    Priority,
    Report,
    ReportHistory,
    ReportLocation,
    ReportMedia,
    ReportStatus,
    StreamSession,
    User,
)
from app.schemas import (
    HistoryOut,
    LocationOut,
    PaginatedReports,
    RelatedReport,
    RelatedReports,
    ReporterDetails,
    ReportOut,
    ReportVideoOut,
    RouteOut,
    SafetyProfile,
)
from app.services import fcm
from app.services.google_maps import GoogleMapsError, LatLng, google_maps
from app.services.realtime import realtime_hub
from app.services.recordings import recording_file
from app.services.reports import (
    REPORT_LOAD,
    get_report,
    history,
    report_outputs_with_transcripts,
    transition_report,
)
from app.services.routing_service import haversine_km

router = APIRouter(prefix="/officer", tags=["Officer reports"])


def _scoped(scope: str, principal: Principal):
    """The reports this queue covers: the officer's offices, or every office when allowed."""
    if scope == "all":
        can_view_all = principal.global_scope or (
            settings.environment == "development" and settings.development_global_officer_queue
        )
        if not can_view_all:
            raise HTTPException(status_code=403, detail="Viewing every office is not enabled")
        return select(Report)
    # "My offices" is real membership, even when the development global
    # queue widens what the principal may open. Global roles without a
    # membership fall back to everything they can see.
    office_ids = principal.member_office_ids or (
        principal.office_ids if principal.global_scope else ()
    )
    return select(Report).where(Report.office_id.in_(office_ids))


def authorize(report: Report, principal: Principal) -> None:
    if not principal.can_access_office(report.office_id):
        raise HTTPException(status_code=403, detail="You do not have access to this report")


async def latest_location_of(db: AsyncSession, report_id: int) -> ReportLocation | None:
    return await db.scalar(
        select(ReportLocation)
        .where(ReportLocation.report_id == report_id)
        .order_by(ReportLocation.recorded_at.desc())
        .limit(1)
    )


@router.get(
    "/reports", response_model=PaginatedReports, summary="List reports for the officer's office"
)
async def list_reports(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: ReportStatus | None = Query(None, alias="status"),
    priority: Priority | None = None,
    category: str | None = None,
    search: str | None = None,
    office_id: int | None = None,
    assigned: Literal["me", "unassigned", "any"] = Query("any"),
    scope: Literal["office", "all"] = Query("office"),
    open_only: bool = False,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> PaginatedReports:
    query = _scoped(scope, principal)
    if open_only:
        query = query.where(Report.status.not_in([ReportStatus.RESOLVED, ReportStatus.CANCELLED]))
    if office_id is not None:
        if not principal.can_access_office(office_id):
            raise HTTPException(status_code=403, detail="You do not have access to this office")
        query = query.where(Report.office_id == office_id)
    if assigned == "me":
        officer_id = principal.officer.id if principal.officer else -1
        query = query.where(Report.assigned_officer_id == officer_id)
    elif assigned == "unassigned":
        query = query.where(Report.assigned_officer_id.is_(None))
    if status_filter:
        query = query.where(Report.status == status_filter)
    if priority:
        query = query.where(Report.priority == priority)
    if category:
        query = query.where(Report.category == category)
    if search:
        term = f"%{search.strip()}%"
        query = query.where(
            or_(
                Report.category.ilike(term),
                Report.title.ilike(term),
                Report.transcript.ilike(term),
                Report.reporter_name.ilike(term),
                Report.description.ilike(term),
                Report.reference_code.ilike(term),
                Report.public_id.ilike(term),
            )
        )
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await db.scalars(
        query.options(*REPORT_LOAD)
        .order_by(Report.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    reports = list(rows.all())
    return PaginatedReports(
        items=await report_outputs_with_transcripts(db, reports),
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/reports/{public_id}", response_model=ReportOut, summary="Open a report")
async def detail(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    report = await get_report(db, public_id)
    authorize(report, principal)
    db.add(audit(principal, "REPORT_VIEWED", "REPORT", public_id))
    await db.commit()
    return report


@router.get(
    "/reports/{public_id}/reporter",
    response_model=ReporterDetails,
    summary="View the reporter and their report history",
)
async def reporter_details(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> ReporterDetails:
    report = await get_report(db, public_id)
    authorize(report, principal)
    user = await db.scalar(
        select(User).options(selectinload(User.account)).where(User.id == report.user_id)
    )
    if not user:
        raise HTTPException(status_code=404, detail="Reporter not found")
    account = user.account
    rows = list(
        (
            await db.scalars(
                select(Report)
                .options(*REPORT_LOAD)
                .where(Report.user_id == user.id)
                .order_by(Report.created_at.desc())
            )
        ).all()
    )
    active = sum(row.status not in {ReportStatus.RESOLVED, ReportStatus.CANCELLED} for row in rows)
    resolved = sum(row.status == ReportStatus.RESOLVED for row in rows)
    db.add(audit(principal, "REPORTER_DETAILS_VIEWED", "REPORT", public_id))
    await db.commit()
    return ReporterDetails(
        name=user.name,
        email=account.email,
        phone=user.phone or account.phone,
        joined_at=account.created_at,
        last_login_at=account.last_login_at,
        total_reports=len(rows),
        active_reports=active,
        resolved_reports=resolved,
        reports=[ReportOut.model_validate(row) for row in rows],
        profile=SafetyProfile.model_validate(user.safety_profile) if user.safety_profile else None,
    )


@router.get(
    "/reports/{public_id}/location",
    response_model=LocationOut | None,
    summary="Get the latest reported location",
)
async def latest_location(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> ReportLocation | None:
    report = await get_report(db, public_id)
    authorize(report, principal)
    return await latest_location_of(db, report.id)


@router.get(
    "/reports/{public_id}/locations",
    response_model=list[LocationOut],
    summary="Get the caller's full chronological location track",
)
async def location_track(
    public_id: str,
    limit: int = Query(default=500, ge=1, le=2000),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[ReportLocation]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    rows = (
        await db.scalars(
            select(ReportLocation)
            .where(ReportLocation.report_id == report.id)
            .order_by(ReportLocation.recorded_at.desc(), ReportLocation.id.desc())
            .limit(limit)
        )
    ).all()
    return list(reversed(rows))


@router.get(
    "/map/tracks",
    response_model=dict[str, list[LocationOut]],
    summary="Chronological location tracks for every open report in scope",
)
async def map_tracks(
    limit_per_report: int = Query(default=120, ge=1, le=500),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, list[LocationOut]]:
    open_query = select(Report.id, Report.public_id).where(
        Report.status.not_in([ReportStatus.RESOLVED, ReportStatus.CANCELLED])
    )
    if not principal.global_scope:
        open_query = open_query.where(Report.office_id.in_(principal.member_office_ids))
    open_rows = (await db.execute(open_query.order_by(Report.created_at.desc()).limit(100))).all()
    if not open_rows:
        return {}
    id_to_public = {row.id: row.public_id for row in open_rows}
    points = (
        await db.scalars(
            select(ReportLocation)
            .where(ReportLocation.report_id.in_(list(id_to_public)))
            .order_by(ReportLocation.recorded_at.asc(), ReportLocation.id.asc())
        )
    ).all()
    tracks: dict[str, list[LocationOut]] = {pid: [] for pid in id_to_public.values()}
    for pt in points:
        pid = id_to_public.get(pt.report_id)
        if pid is not None:
            tracks[pid].append(LocationOut.model_validate(pt))
    return {pid: pts[-limit_per_report:] for pid, pts in tracks.items() if pts}


@router.get(
    "/reports/{public_id}/route",
    response_model=RouteOut,
    summary="Get the driving route from the assigned office to the latest location",
)
async def route(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> RouteOut:
    report = await get_report(db, public_id)
    authorize(report, principal)
    if not google_maps.enabled:
        raise HTTPException(status_code=503, detail="Google Maps is not configured")
    latest = await latest_location_of(db, report.id)
    if latest:
        destination = LatLng(latest.latitude, latest.longitude)
        accuracy = latest.accuracy
    else:
        destination = LatLng(report.initial_latitude, report.initial_longitude)
        accuracy = report.location_accuracy
    origin = LatLng(report.office.latitude, report.office.longitude)
    try:
        summary = await google_maps.compute_route(origin, destination)
    except GoogleMapsError as exc:
        raise HTTPException(status_code=502, detail="The route is unavailable") from exc
    if summary is None:
        raise HTTPException(status_code=404, detail="No driving route was found")
    return RouteOut(
        origin_latitude=origin.latitude,
        origin_longitude=origin.longitude,
        destination_latitude=destination.latitude,
        destination_longitude=destination.longitude,
        accuracy=accuracy,
        duration_seconds=summary.duration_seconds,
        distance_meters=summary.distance_meters,
        encoded_polyline=summary.encoded_polyline,
    )


@router.get(
    "/reports/{public_id}/history",
    response_model=list[HistoryOut],
    summary="Get the report timeline",
)
async def report_history(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[ReportHistory]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    rows = await db.scalars(
        select(ReportHistory)
        .where(ReportHistory.report_id == report.id)
        .order_by(ReportHistory.created_at)
    )
    return list(rows.all())


@router.get(
    "/reports/{public_id}/videos",
    response_model=list[ReportVideoOut],
    summary="List every saved video for a report",
)
async def report_videos(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[ReportVideoOut]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    videos: list[ReportVideoOut] = []
    session = await db.scalar(select(StreamSession).where(StreamSession.report_id == report.id))
    if session and session.recording_key:
        recording = await recording_file(session.recording_key)
        if recording is not None:
            videos.append(
                ReportVideoOut(
                    id="live-recording",
                    label="Emergency live-video recording",
                    mime_type="video/mp4",
                    size=recording.stat().st_size,
                    created_at=session.started_at or report.created_at,
                )
            )
    rows = await db.scalars(
        select(ReportMedia)
        .where(ReportMedia.report_id == report.id, ReportMedia.media_type == "video")
        .order_by(ReportMedia.created_at.desc())
    )
    for media in rows.all():
        path = settings.upload_dir / media.storage_key
        if path.is_file():
            videos.append(
                ReportVideoOut(
                    id=f"upload-{media.id}",
                    label="Signing video from the Equal app"
                    if media.uploaded_by == "live-stream"
                    else "Submitted video",
                    mime_type=media.mime_type,
                    size=media.size,
                    created_at=media.created_at,
                )
            )
    return sorted(videos, key=lambda item: item.created_at, reverse=True)


@router.get(
    "/reports/{public_id}/videos/{video_id}",
    summary="Play a saved report video",
)
async def play_report_video(
    public_id: str,
    video_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    report = await get_report(db, public_id)
    authorize(report, principal)
    path: Path | None = None
    mime_type = "video/mp4"
    if video_id == "live-recording":
        session = await db.scalar(select(StreamSession).where(StreamSession.report_id == report.id))
        if session and session.recording_key:
            path = await recording_file(session.recording_key)
    elif video_id.startswith("upload-"):
        try:
            media_id = int(video_id.removeprefix("upload-"))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Video not found") from exc
        media = await db.scalar(
            select(ReportMedia).where(
                ReportMedia.id == media_id,
                ReportMedia.report_id == report.id,
                ReportMedia.media_type == "video",
            )
        )
        if media:
            path = settings.upload_dir / media.storage_key
            mime_type = media.mime_type
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    db.add(audit(principal, "SAVED_VIDEO_VIEWED", "REPORT", public_id, {"video_id": video_id}))
    await db.commit()
    return FileResponse(path, media_type=mime_type)


@router.get(
    "/reports/{public_id}/related",
    response_model=RelatedReports,
    summary="Get relevant previous reports",
)
async def related(
    public_id: str,
    limit: int = Query(5, ge=1, le=20),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> RelatedReports:
    current = await get_report(db, public_id)
    authorize(current, principal)
    rows = list(
        (
            await db.scalars(
                select(Report)
                .options(*REPORT_LOAD)
                .where(Report.id != current.id, Report.office_id.in_(principal.office_ids))
                .order_by(Report.created_at.desc())
                .limit(100)
            )
        ).all()
    )

    def output(report: Report, relation: str, distance: float | None = None) -> RelatedReport:
        return RelatedReport(
            **ReportOut.model_validate(report).model_dump(),
            relation=relation,
            distance_km=round(distance, 2) if distance is not None else None,
        )

    distances = sorted(
        (
            (
                row,
                haversine_km(
                    current.initial_latitude,
                    current.initial_longitude,
                    row.initial_latitude,
                    row.initial_longitude,
                ),
            )
            for row in rows
        ),
        key=lambda item: item[1],
    )
    nearby = [output(row, "nearby", distance) for row, distance in distances if distance <= 10][
        :limit
    ]
    same_user = [
        output(row, "same_user", distance)
        for row, distance in distances
        if row.user_id == current.user_id
    ][:limit]
    same_office = [
        output(row, "same_office", distance)
        for row, distance in distances
        if row.office_id == current.office_id
    ][:limit]
    return RelatedReports(nearby=nearby, same_user=same_user, same_office=same_office)


# What the caller's phone shows at each step: (title, body, notification channel).
STATUS_PUSH = {
    "acknowledge": (
        "Your report was received",
        "A responder has read your report.",
        fcm.REPORT_UPDATES,
    ),
    "respond": ("Help is on the way", "A unit is on the way to you.", fcm.EMERGENCY_ALERTS),
    "arrive": ("Responders have arrived", "Responders are at your location.", fcm.EMERGENCY_ALERTS),
    "resolve": ("Report resolved", "Responders closed your report.", fcm.REPORT_UPDATES),
}


async def apply_action(
    public_id: str,
    action: str,
    principal: Principal,
    db: AsyncSession,
    background: BackgroundTasks,
) -> Report:
    if not principal.can(Permission.REPORTS_RESPOND):
        raise HTTPException(status_code=403, detail="Your role cannot respond to reports")
    if not principal.officer:
        raise HTTPException(status_code=403, detail="An officer profile is required")
    report = await transition_report(
        db, public_id, principal.officer.id, principal.office_ids, action, principal.account.id
    )
    await realtime_hub.office_event(
        report.office_id,
        {"type": "report.updated", "report_id": public_id, "status": report.status.value},
    )
    await realtime_hub.user_event(
        report.user_id,
        {"type": "report.updated", "report_id": public_id, "status": report.status.value},
    )
    title, body, channel = STATUS_PUSH[action]
    background.add_task(
        fcm.notify_caller,
        report,
        title,
        body,
        "report_status",
        channel_id=channel,
        extra={"status": report.status.value},
    )
    return report


@router.post(
    "/reports/{public_id}/acknowledge",
    response_model=ReportOut,
    summary="Acknowledge and take a report",
)
async def acknowledge(
    public_id: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    return await apply_action(public_id, "acknowledge", principal, db, background)


@router.post(
    "/reports/{public_id}/respond",
    response_model=ReportOut,
    summary="Mark the officer as responding",
)
async def respond(
    public_id: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    return await apply_action(public_id, "respond", principal, db, background)


@router.post(
    "/reports/{public_id}/arrive", response_model=ReportOut, summary="Mark the officer as arrived"
)
async def arrive(
    public_id: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    return await apply_action(public_id, "arrive", principal, db, background)


class Resolution(BaseModel):
    note: str = Field(default="", max_length=1000)


@router.post("/reports/{public_id}/resolve", response_model=ReportOut, summary="Resolve the report")
async def resolve(
    public_id: str,
    background: BackgroundTasks,
    data: Resolution | None = None,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    """The note is the outcome on record (what happened, FIR number); it prints with the case."""
    report = await apply_action(public_id, "resolve", principal, db, background)
    if data and data.note.strip():
        db.add(
            history(
                report,
                "RESOLUTION_NOTE",
                "OFFICER",
                principal.officer.id,  # type: ignore[union-attr]
                metadata={"text": data.note.strip(), "officer": principal.officer.name},  # type: ignore[union-attr]
            )
        )
        await db.commit()
    return report


# --- case work: notes, messages to the caller, hand-back, shift summary -------


class CaseText(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


async def _case_entry(
    public_id: str, event: str, text: str, principal: Principal, db: AsyncSession
) -> Report:
    if not principal.can(Permission.REPORTS_RESPOND) or not principal.officer:
        raise HTTPException(status_code=403, detail="Your role cannot work on reports")
    report = await get_report(db, public_id)
    authorize(report, principal)
    db.add(
        history(
            report,
            event,
            "OFFICER",
            principal.officer.id,
            metadata={"text": text.strip(), "officer": principal.officer.name},
        )
    )
    await db.commit()
    await realtime_hub.office_event(
        report.office_id, {"type": "report.updated", "report_id": public_id}
    )
    return report


@router.post("/reports/{public_id}/notes", status_code=201, summary="Add an internal case note")
async def add_note(
    public_id: str,
    data: CaseText,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    await _case_entry(public_id, "NOTE", data.text, principal, db)
    return {"status": "saved"}


@router.post(
    "/reports/{public_id}/messages", status_code=201, summary="Send a text message to the caller"
)
async def message_caller(
    public_id: str,
    data: CaseText,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Deaf callers cannot take a phone call; this reaches them in the app instead."""
    report = await _case_entry(public_id, "MESSAGE_TO_CALLER", data.text, principal, db)
    text = data.text.strip()
    # Callers whose duplicate reports were merged into this one get the same updates.
    children = list(
        (await db.scalars(select(Report).where(Report.merged_into_id == report.id))).all()
    )
    for child in children:
        db.add(
            history(
                child,
                "MESSAGE_TO_CALLER",
                "OFFICER",
                principal.officer.id,  # type: ignore[union-attr]
                metadata={"text": text, "officer": principal.officer.name},  # type: ignore[union-attr]
            )
        )
    await db.commit()
    for target in (report, *children):
        await realtime_hub.user_event(
            target.user_id,
            {"type": "report.message", "report_id": target.public_id, "text": text},
        )
        background.add_task(
            fcm.notify_caller,
            target,
            f"Message from {principal.officer.name}",  # type: ignore[union-attr]
            text,
            "responder_message",
            "report_chat",
            channel_id=fcm.RESPONDER_MESSAGES,
        )
    return {"status": "sent"}


@router.post("/reports/{public_id}/release", response_model=ReportOut, summary="Hand a report back")
async def release(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> Report:
    """Returns a report the officer holds, not yet on scene, to the unclaimed queue."""
    if not principal.officer:
        raise HTTPException(status_code=403, detail="An officer profile is required")
    report = await get_report(db, public_id)
    authorize(report, principal)
    if report.assigned_officer_id != principal.officer.id:
        raise HTTPException(status_code=403, detail="This report is assigned to another officer")
    if report.status not in {
        ReportStatus.ACKNOWLEDGED,
        ReportStatus.ASSIGNED,
        ReportStatus.RESPONDING,
    }:
        raise HTTPException(
            status_code=409, detail="Only reports not yet on scene can be handed back"
        )
    old = report.status
    report.status = ReportStatus.NEW
    report.assigned_officer_id = None
    report.assigned_officer = None  # loaded relationship would otherwise still name them
    db.add(history(report, "OFFICER_RELEASED", "OFFICER", principal.officer.id, old))
    db.add(audit(principal, "OFFICER_RELEASED", "REPORT", public_id))
    await db.commit()
    for send in (realtime_hub.office_event, realtime_hub.user_event):
        await send(
            report.office_id if send is realtime_hub.office_event else report.user_id,
            {"type": "report.updated", "report_id": public_id, "status": "NEW"},
        )
    return await get_report(db, public_id)


class ShiftSummary(BaseModel):
    active: int
    resolved_today: int
    avg_pickup_minutes: float | None


@router.get("/me/summary", response_model=ShiftSummary, summary="The officer's own day so far")
async def my_summary(
    principal: Principal = Depends(require_officer), db: AsyncSession = Depends(get_db)
) -> ShiftSummary:
    if not principal.officer:
        return ShiftSummary(active=0, resolved_today=0, avg_pickup_minutes=None)
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    mine = Report.assigned_officer_id == principal.officer.id
    active = await db.scalar(
        select(func.count()).where(
            mine, Report.status.not_in([ReportStatus.RESOLVED, ReportStatus.CANCELLED])
        )
    )
    resolved = await db.scalar(
        select(func.count()).where(
            mine, Report.status == ReportStatus.RESOLVED, Report.resolved_at >= start
        )
    )
    picked = (
        await db.execute(
            select(Report.created_at, Report.acknowledged_at).where(
                mine, Report.acknowledged_at >= start
            )
        )
    ).all()
    waits = [(ack - created).total_seconds() / 60 for created, ack in picked if ack and created]
    return ShiftSummary(
        active=active or 0,
        resolved_today=resolved or 0,
        avg_pickup_minutes=round(sum(waits) / len(waits), 1) if waits else None,
    )


class QueueStats(BaseModel):
    open: int
    unclaimed: int
    urgent: int
    responding: int
    resolved_today: int


@router.get("/reports-stats", response_model=QueueStats, summary="Queue counts, all reports")
async def queue_stats(
    scope: Literal["office", "all"] = Query("office"),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> QueueStats:
    """Counted in the database, so the dashboard is right past the newest 100 reports."""
    base = _scoped(scope, principal).subquery()
    open_ = base.c.status.not_in([ReportStatus.RESOLVED.value, ReportStatus.CANCELLED.value])
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    def count(*conditions):
        return select(func.count()).select_from(base).where(*conditions).scalar_subquery()

    row = (
        await db.execute(
            select(
                count(open_),
                count(open_, base.c.assigned_officer_id.is_(None)),
                count(open_, base.c.priority != Priority.NORMAL.value),
                count(
                    base.c.status.in_([ReportStatus.RESPONDING.value, ReportStatus.ARRIVED.value])
                ),
                count(base.c.status == ReportStatus.RESOLVED.value, base.c.resolved_at >= start),
            )
        )
    ).one()
    return QueueStats(
        open=row[0], unclaimed=row[1], urgent=row[2], responding=row[3], resolved_today=row[4]
    )
