"""Officer tools beyond the report workflow: duty status, position, push notifications, handover,
escalation, merging duplicate reports, and scene photos from the caller."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.officer_reports import authorize
from app.core.config import settings
from app.core.permissions import Permission
from app.db import get_db
from app.dependencies import Principal, audit, require_officer, token_to_remove
from app.models import Officer, Report, ReportHistory, ReportStatus
from app.schemas import DeviceRegistered, DeviceTokenIn, OfficerNotificationStatus
from app.services import fcm
from app.services.realtime import realtime_hub
from app.services.reports import get_report, history

router = APIRouter(prefix="/officer", tags=["Officer tools"])

OPEN_HELD = {ReportStatus.ACKNOWLEDGED, ReportStatus.ASSIGNED, ReportStatus.RESPONDING}
CLOSED = {ReportStatus.RESOLVED, ReportStatus.CANCELLED}


def _officer(principal: Principal) -> Officer:
    if not principal.officer or not principal.can(Permission.REPORTS_RESPOND):
        raise HTTPException(status_code=403, detail="An officer profile is required")
    return principal.officer


# --- duty status ------------------------------------------------------------

DutyStatus = Literal["on_duty", "break", "off_duty"]


class Duty(BaseModel):
    status: DutyStatus


@router.get("/me/duty", response_model=Duty, summary="My duty status")
async def get_duty(principal: Principal = Depends(require_officer)) -> Duty:
    return Duty(status=_officer(principal).duty_status)  # type: ignore[arg-type]


@router.put("/me/duty", response_model=Duty, summary="Set my duty status")
async def set_duty(
    data: Duty, principal: Principal = Depends(require_officer), db: AsyncSession = Depends(get_db)
) -> Duty:
    officer = _officer(principal)
    officer.duty_status = data.status
    db.add(officer)
    db.add(audit(principal, "DUTY_CHANGED", "OFFICER", str(officer.id), {"status": data.status}))
    await db.commit()
    for office_id in principal.member_office_ids:
        await realtime_hub.office_event(
            office_id, {"type": "officer.duty", "officer_id": officer.id, "status": data.status}
        )
    return data


# --- position while responding ---------------------------------------------


class Position(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


@router.post("/me/location", status_code=204, summary="Share my position while responding")
async def share_location(
    data: Position,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Callers see how far away their officer is. Only the latest point is kept."""
    officer = _officer(principal)
    officer.last_latitude, officer.last_longitude = data.latitude, data.longitude
    officer.last_location_at = datetime.now(UTC)
    db.add(officer)
    await db.commit()
    rows = await db.scalars(
        select(Report).where(
            Report.assigned_officer_id == officer.id, Report.status == ReportStatus.RESPONDING
        )
    )
    for report in rows.all():
        await realtime_hub.user_event(
            report.user_id, {"type": "report.updated", "report_id": report.public_id}
        )


# --- push notifications -----------------------------------------------------


@router.post(
    "/devices/fcm-token", response_model=DeviceRegistered, summary="Register my device for push"
)
async def register_device(
    payload: DeviceTokenIn,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> DeviceRegistered:
    await fcm.register_token(db, principal.account.id, **payload.model_dump())
    return DeviceRegistered(fcm_configured=fcm.is_configured())


@router.delete("/devices/fcm-token", summary="Stop push to my device")
async def remove_device(
    token: str = Depends(token_to_remove),
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    await fcm.remove_token(db, principal.account.id, token)
    return {"removed": True}


@router.get(
    "/notifications/status",
    response_model=OfficerNotificationStatus,
    summary="Whether pushes can reach my devices",
)
async def notification_status(
    principal: Principal = Depends(require_officer), db: AsyncSession = Depends(get_db)
) -> OfficerNotificationStatus:
    return OfficerNotificationStatus(
        fcm_configured=fcm.is_configured(),
        active_tokens=await fcm.active_token_count(db, principal.account.id),
        project_id_set=fcm.project_id_set(),
    )


@router.post(
    "/notifications/test", response_model=fcm.SendResult, summary="Send a test push to my devices"
)
async def test_notification(principal: Principal = Depends(require_officer)) -> fcm.SendResult:
    return await fcm.notify_account(
        principal.account.id, "Test notification", "Push notifications work.", {"type": "test"}
    )


# --- shift handover ---------------------------------------------------------


class Handover(BaseModel):
    note: str = Field(min_length=1, max_length=1000)


class HandoverResult(BaseModel):
    handed_over: int
    kept_on_scene: int


@router.post("/me/handover", response_model=HandoverResult, summary="End of shift handover")
async def handover(
    data: Handover,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> HandoverResult:
    """Returns every held report not yet on scene to the queue with the note attached.
    Reports already on scene stay with the officer: someone is physically there."""
    officer = _officer(principal)
    rows = list(
        (
            await db.scalars(
                select(Report).where(
                    Report.assigned_officer_id == officer.id, Report.status.not_in(CLOSED)
                )
            )
        ).all()
    )
    moved = [r for r in rows if r.status in OPEN_HELD]
    text = data.note.strip()
    for report in moved:
        old = report.status
        report.status = ReportStatus.NEW
        report.assigned_officer_id = None
        db.add(
            history(
                report,
                "HANDOVER",
                "OFFICER",
                officer.id,
                old,
                {"text": text, "officer": officer.name},
            )
        )
    officer.duty_status = "off_duty"
    db.add(audit(principal, "SHIFT_HANDOVER", "OFFICER", str(officer.id), {"count": len(moved)}))
    await db.commit()
    for report in moved:
        event = {"type": "report.updated", "report_id": report.public_id, "status": "NEW"}
        await realtime_hub.office_event(report.office_id, event)
        await realtime_hub.user_event(report.user_id, event)
    return HandoverResult(handed_over=len(moved), kept_on_scene=len(rows) - len(moved))


# --- escalation -------------------------------------------------------------

ESCALATIONS = {"backup": "Backup", "ambulance": "Ambulance", "fire": "Fire service"}


class Escalation(BaseModel):
    kind: Literal["backup", "ambulance", "fire"]
    note: str | None = Field(default=None, max_length=500)


@router.post("/reports/{public_id}/escalate", status_code=201, summary="Ask for more help")
async def escalate(
    public_id: str,
    data: Escalation,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    officer = _officer(principal)
    report = await get_report(db, public_id)
    authorize(report, principal)
    if report.status in CLOSED:
        raise HTTPException(status_code=409, detail="This report is closed")
    metadata = {
        "kind": data.kind,
        "label": ESCALATIONS[data.kind],
        "text": (data.note or "").strip(),
        "officer": officer.name,
    }
    db.add(history(report, "ESCALATED", "OFFICER", officer.id, metadata=metadata))
    db.add(audit(principal, "ESCALATED", "REPORT", public_id, metadata))
    await db.commit()
    await realtime_hub.office_event(
        report.office_id, {"type": "report.escalated", "report_id": public_id, **metadata}
    )
    return {"status": "sent"}


# --- merge duplicates -------------------------------------------------------


class MergeRequest(BaseModel):
    into: str = Field(min_length=1, max_length=36, description="public_id of the main report")


MERGED_MESSAGE = (
    "Other people reported the same incident. Officers are handling it together. "
    "You will get the same updates here."
)


@router.post("/reports/{public_id}/merge", status_code=201, summary="Fold a duplicate in")
async def merge(
    public_id: str,
    data: MergeRequest,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Closes this report as a duplicate of `into`. Messages to the main report reach
    this caller too."""
    officer = _officer(principal)
    if public_id == data.into:
        raise HTTPException(status_code=422, detail="Choose a different report to merge into")
    duplicate = await get_report(db, public_id)
    main = await get_report(db, data.into)
    authorize(duplicate, principal)
    authorize(main, principal)
    if duplicate.status in CLOSED or main.status in CLOSED:
        raise HTTPException(status_code=409, detail="Both reports must be open")
    if main.merged_into_id:
        raise HTTPException(status_code=409, detail="That report was itself merged; use its main")
    old = duplicate.status
    duplicate.status = ReportStatus.CANCELLED
    duplicate.merged_into_id = main.id
    ref = main.reference_code or main.public_id[:8]
    db.add_all(
        [
            history(
                duplicate,
                "MERGED",
                "OFFICER",
                officer.id,
                old,
                {"into": main.public_id, "ref": ref},
            ),
            history(
                main,
                "DUPLICATE_ADDED",
                "OFFICER",
                officer.id,
                metadata={"from": duplicate.public_id, "ref": duplicate.reference_code},
            ),
            history(
                duplicate,
                "MESSAGE_TO_CALLER",
                "OFFICER",
                officer.id,
                metadata={"text": MERGED_MESSAGE, "officer": officer.name},
            ),
            audit(principal, "REPORT_MERGED", "REPORT", public_id, {"into": main.public_id}),
        ]
    )
    await db.commit()
    for report in (duplicate, main):
        await realtime_hub.office_event(
            report.office_id, {"type": "report.updated", "report_id": report.public_id}
        )
    await realtime_hub.user_event(
        duplicate.user_id,
        {"type": "report.message", "report_id": public_id, "text": MERGED_MESSAGE},
    )
    background.add_task(
        fcm.notify_caller,
        duplicate,
        f"Message from {officer.name}",
        MERGED_MESSAGE,
        "responder_message",
        "report_chat",
        channel_id=fcm.RESPONDER_MESSAGES,
    )
    return {"status": "merged"}


async def merged_children(db: AsyncSession, report: Report) -> list[Report]:
    return list((await db.scalars(select(Report).where(Report.merged_into_id == report.id))).all())


# --- scene photos -----------------------------------------------------------


@router.post("/reports/{public_id}/photo-request", status_code=201, summary="Ask for a photo")
async def request_photo(
    public_id: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    officer = _officer(principal)
    report = await get_report(db, public_id)
    authorize(report, principal)
    if report.status in CLOSED:
        raise HTTPException(status_code=409, detail="This report is closed")
    db.add(
        history(
            report, "PHOTO_REQUESTED", "OFFICER", officer.id, metadata={"officer": officer.name}
        )
    )
    await db.commit()
    await realtime_hub.user_event(
        report.user_id, {"type": "report.photo_requested", "report_id": public_id}
    )
    background.add_task(
        fcm.notify_caller,
        report,
        "An officer is asking for a photo",
        "Open your report to send a photo of the scene, if it is safe.",
        "photo_request",
        channel_id=fcm.EMERGENCY_ALERTS,
    )
    return {"status": "requested"}


class PhotoOut(BaseModel):
    id: int
    created_at: datetime


@router.get("/reports/{public_id}/photos", response_model=list[PhotoOut], summary="Scene photos")
async def list_photos(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[PhotoOut]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    rows = await db.scalars(
        select(ReportHistory)
        .where(ReportHistory.report_id == report.id, ReportHistory.event == "PHOTO_ADDED")
        .order_by(ReportHistory.created_at.desc())
    )
    return [PhotoOut(id=row.id, created_at=row.created_at) for row in rows.all()]


@router.get("/reports/{public_id}/photos/{photo_id}", summary="One scene photo")
async def get_photo(
    public_id: str,
    photo_id: int,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    report = await get_report(db, public_id)
    authorize(report, principal)
    row = await db.scalar(
        select(ReportHistory).where(
            ReportHistory.id == photo_id,
            ReportHistory.report_id == report.id,
            ReportHistory.event == "PHOTO_ADDED",
        )
    )
    key = row.event_metadata.get("key") if row else None
    path = settings.upload_dir / "photos" / key if key else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Photo not found")
    db.add(audit(principal, "PHOTO_VIEWED", "REPORT", public_id, {"photo": photo_id}))
    await db.commit()
    return FileResponse(path, media_type=row.event_metadata.get("type", "image/jpeg"))


@router.get("/reports/{public_id}/audio", response_model=list[PhotoOut], summary="Caller audio")
async def list_audio(
    public_id: str,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> list[PhotoOut]:
    report = await get_report(db, public_id)
    authorize(report, principal)
    rows = await db.scalars(
        select(ReportHistory)
        .where(ReportHistory.report_id == report.id, ReportHistory.event == "AUDIO_ADDED")
        .order_by(ReportHistory.created_at.desc())
    )
    return [PhotoOut(id=row.id, created_at=row.created_at) for row in rows.all()]


@router.get("/reports/{public_id}/audio/{clip_id}", summary="One audio clip")
async def get_audio(
    public_id: str,
    clip_id: int,
    principal: Principal = Depends(require_officer),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    report = await get_report(db, public_id)
    authorize(report, principal)
    row = await db.scalar(
        select(ReportHistory).where(
            ReportHistory.id == clip_id,
            ReportHistory.report_id == report.id,
            ReportHistory.event == "AUDIO_ADDED",
        )
    )
    key = row.event_metadata.get("key") if row else None
    path = settings.upload_dir / "audio" / key if key else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Audio not found")
    db.add(audit(principal, "AUDIO_PLAYED", "REPORT", public_id, {"clip": clip_id}))
    await db.commit()
    return FileResponse(path, media_type="audio/mp4")
