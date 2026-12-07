"""The Equal mobile app's API.

Mounted under `/app`, away from the endpoints this service already serves, so
the two never collide: `POST /reports`, `GET /reports/{public_id}` and
`GET /auth/me` all exist here under different shapes, and the console's clients
must keep seeing theirs. The app's base address is configured at runtime, so
pointing it at `https://host/app` needs no change to the app itself.

Everything here reads and writes the same `reports` table the console works
from. What differs is the dialect — see `app/services/mobile_reports.py`.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.reports import add_location
from app.api.streams import record_video, start_video, stop_video
from app.core.config import settings
from app.core.security import create_token, hash_password, verify_password
from app.db import get_db
from app.dependencies import Principal, require_user, token_to_remove
from app.models import (
    Account,
    AccountStatus,
    AuditLog,
    Office,
    Report,
    ReportHistory,
    ReportStatus,
    Role,
    StreamSession,
    User,
)
from app.schemas import (
    DeviceRegistered,
    DeviceTokenIn,
    LocationCreate,
    LocationOut,
    NotificationStatus,
    SafetyProfile,
    StreamState,
)
from app.schemas_mobile import (
    HealthResponse,
    LoginRequest,
    LoginResponse,
    MobileUser,
    PredictionResponse,
    RegisterRequest,
    ReportListResponse,
    ReportResponse,
    ReportSubmission,
    ResponderMessage,
    StationListResponse,
    StationResponse,
)
from app.services import audio_analysis, fcm, pipelines
from app.services.audio_analysis import analyze_audio, screen_held_audio
from app.services.face_auth import ENROLL_PHOTOS, FaceError, FaceUnavailable, face_matcher
from app.services.geocoding import geocode_report
from app.services.mobile_reports import (
    PRIORITY_BY_SEVERITY,
    new_reference_code,
    to_app_report,
    utc,
)
from app.services.realtime import realtime_hub
from app.services.routing_service import haversine_km, routing_service
from app.services.stream_media import link_stream
from app.services.transcription import model_status, transcribe_video

log = logging.getLogger(__name__)
router = APIRouter(tags=["Equal mobile app"])

VIDEO_SUFFIXES = {".mp4", ".mov", ".avi", ".webm"}


def display_name_from(identifier: str) -> str:
    """Turns "priya.n@mail.com" or "+91 98765 43210" into something addressable."""
    local = identifier.strip().split("@")[0]
    words = [
        word for word in local.replace("_", " ").replace(".", " ").replace("-", " ").split() if word
    ]
    if not words or not any(character.isalpha() for word in words for character in word):
        return f"Caller {local[-4:]}" if len(local) >= 4 else "Caller"
    return " ".join(word.capitalize() for word in words)


# --- readiness --------------------------------------------------------------


@router.get("/health", summary="Whether signing will work at all")
async def health() -> HealthResponse:
    """The app's pre-flight check, shown on the home screen.

    Reports whether the transcription model can run, not merely whether this
    service is up — it is the only warning a caller gets before they start
    signing at a camera.
    """
    ready, reason = await model_status()
    return HealthResponse(status="ok", model_loaded=ready, model_error=reason)


# --- recognition ------------------------------------------------------------


@router.post("/api/v1/predict", response_model=PredictionResponse, summary="Recognise one clip")
async def predict(file: UploadFile = File(...)) -> PredictionResponse:
    """One short clip in, one recognised word out.

    An adapter over the same transcriber the console uses. That one answers with
    a word-timed transcript; the app treats a response as a single sign and
    stitches multi-word messages itself from several clips, so this returns the
    strongest word rather than the joined transcript — sending the whole string
    would make the app count one clip twice.

    Unauthenticated, because the app records before anyone signs in and a person
    in trouble should not meet a login screen first. The service-wide rate limit
    is what stands between that and an open door to a subprocess.
    """
    suffix = Path(file.filename or "clip.mp4").suffix.lower()
    if suffix not in VIDEO_SUFFIXES:
        # Matches the app's own error handling: it distinguishes an unreadable
        # recording from an offline model, and says something different for each.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That recording couldn't be read. Please record again.",
        )

    temp_path: Path | None = None
    total = 0
    try:
        with NamedTemporaryFile(suffix=suffix, delete=False) as temporary:
            temp_path = Path(temporary.name)
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="The signing clip is too large.",
                    )
                temporary.write(chunk)
        if total == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="That recording came out empty. Please record again.",
            )

        result = await transcribe_video(temp_path)
        words = result.get("words") or []
        if not words:
            # A clip the model could not read anything from. "Unknown" is a word
            # the app already handles; an error would lose the caller's clip.
            return PredictionResponse(label="Unknown", confidence=0.0)
        best = max(words, key=lambda word: word.get("confidence", 0.0))
        if (best.get("confidence") or 0.0) < settings.predict_min_confidence:
            return PredictionResponse(label="Unknown", confidence=best.get("confidence"))
        return PredictionResponse(
            label=best.get("word", "Unknown"),
            confidence=best.get("confidence"),
        )
    finally:
        await file.close()
        if temp_path:
            temp_path.unlink(missing_ok=True)


# --- accounts ---------------------------------------------------------------


def normalize_identifier(identifier: str) -> str:
    """One spelling per person, so the same details always reach the same account.

    Emails are case-insensitive in practice; phone numbers arrive with whatever
    spacing and punctuation the keyboard offered. Anything else (a
    disability-services ID) is kept as typed, trimmed.
    """
    value = identifier.strip()
    if "@" in value:
        return value.lower()
    compact = re.sub(r"[\s().-]", "", value)
    if re.fullmatch(r"\+?\d{6,15}", compact):
        return compact
    return value


async def _account_for(db: AsyncSession, identifier: str) -> Account | None:
    """Looks the identifier up normalised, then as typed.

    Accounts made before identifiers were normalised were stored verbatim; the
    second lookup keeps their owners from finding an empty account.
    """
    normalized = normalize_identifier(identifier)
    account = await db.scalar(select(Account).where(Account.email == normalized))
    if account is None and normalized != identifier.strip():
        account = await db.scalar(select(Account).where(Account.email == identifier.strip()))
    return account


def _require_identifier(identifier: str) -> str:
    if not identifier.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a phone number, email, or ID to continue.",
        )
    return normalize_identifier(identifier)


def _signed_in(account: Account, profile: User, identifier: str) -> LoginResponse:
    # Deliberately long-lived. The console rotates a 15-minute token against a
    # refresh endpoint; the app holds one token and has no refresh flow, and
    # being signed out mid-emergency is not a failure worth designing in.
    lifetime = timedelta(days=settings.mobile_access_token_days)
    token, _ = create_token(account.id, Role.USER, "access", lifetime)
    return LoginResponse(
        user=MobileUser(
            id=f"usr_{profile.id}",
            display_name=profile.name,
            identifier=identifier,
        ),
        access_token=token,
        expires_at=datetime.now(UTC) + lifetime,
    )


REJECTED = "Those sign-in details weren't accepted."

# Per-identifier lockout: the IP rate limit alone lets a 4-digit passcode or a face be
# guessed from many addresses. Keyed on the identifier, so unknown ones lock the same way
# and the lock says nothing about who has an account.
# shortcut: in-process memory, resets on restart and is per worker; move to the DB or Redis
# when the API runs more than one process.
MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
_failures: dict[str, list[float]] = {}


def _check_lock(identifier: str) -> None:
    now = time.monotonic()
    recent = [t for t in _failures.get(identifier, []) if t > now - LOCK_SECONDS]
    _failures[identifier] = recent
    if len(recent) >= MAX_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many tries. Wait 15 minutes, or call 112 in an emergency.",
        )


def _failed(identifier: str, detail: str = REJECTED) -> HTTPException:
    _failures.setdefault(identifier, []).append(time.monotonic())
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


@router.post(
    "/api/v1/auth/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an account from the app",
)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> LoginResponse:
    """Creates a caller's account and signs them in.

    The account is what ties reports to a person rather than to a phone: sign in
    with the same identifier and passcode anywhere and the same reports come back.

    ⚠️ The identifier is still not verified (no OTP), so it is a username, not
    proof of identity. The passcode is what protects the account.

    Accounts created before passcodes were required were hashed against the
    identifier itself; registering on one of those claims it, so its owner keeps
    their history instead of meeting "already taken".
    """
    identifier = _require_identifier(payload.identifier)
    account = await _account_for(db, payload.identifier)

    if account is not None:
        legacy = account.role == Role.USER and verify_password(account.email, account.password_hash)
        if not legacy:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account already exists for those details. Sign in instead.",
            )
        if account.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account has been suspended. Call 112 in an emergency.",
            )
        account.password_hash = hash_password(payload.passcode)
        profile = await db.scalar(select(User).where(User.account_id == account.id))
        if profile is None:
            profile = User(account_id=account.id, name=display_name_from(account.email))
            db.add(profile)
        if payload.display_name.strip():
            profile.name = payload.display_name.strip()
        identifier = account.email
    else:
        account = Account(
            email=identifier,
            password_hash=hash_password(payload.passcode),
            role=Role.USER,
            status=AccountStatus.ACTIVE,
        )
        db.add(account)
        await db.flush()
        profile = User(
            account_id=account.id,
            name=payload.display_name.strip() or display_name_from(identifier),
            phone=identifier if "@" not in identifier else None,
        )
        db.add(profile)

    await db.flush()
    account.last_login_at = datetime.now(UTC)
    db.add(
        AuditLog(
            actor_type="USER",
            actor_id=account.id,
            action="APP_ACCOUNT_REGISTERED",
            target_type="ACCOUNT",
            target_id=str(account.id),
        )
    )
    await db.commit()
    return _signed_in(account, profile, identifier)


@router.post("/api/v1/auth/login", response_model=LoginResponse, summary="Sign in from the app")
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> LoginResponse:
    """Signs a caller in to an account made with `/auth/register`.

    The same answer for an unknown identifier and a wrong passcode, so this
    cannot be used to find out who has an account.
    """
    _require_identifier(payload.identifier)
    if not payload.passcode:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter your passcode to continue.",
        )

    key = normalize_identifier(payload.identifier)
    _check_lock(key)
    account = await _account_for(db, payload.identifier)
    # An officer account signing in through the app would get a token the
    # console's own endpoints would then honour, so only USER accounts qualify.
    if (
        account is None
        or account.role != Role.USER
        or not verify_password(payload.passcode, account.password_hash)
    ):
        raise _failed(key)
    _failures.pop(key, None)
    if account.status != AccountStatus.ACTIVE:
        # Blocked from the console's Reporters page.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been suspended. Call 112 in an emergency.",
        )

    profile = await db.scalar(select(User).where(User.account_id == account.id))
    if profile is None:
        profile = User(account_id=account.id, name=display_name_from(account.email))
        db.add(profile)
        await db.flush()

    account.last_login_at = datetime.now(UTC)
    await db.commit()
    return _signed_in(account, profile, account.email)


@router.get("/api/v1/auth/me", response_model=MobileUser, summary="Check a stored token")
async def me(principal: Principal = Depends(require_user)) -> MobileUser:
    """Lets the app check a stored token is still good before trusting it."""
    return MobileUser(
        id=f"usr_{principal.user.id}",  # type: ignore[union-attr]
        display_name=principal.user.name,  # type: ignore[union-attr]
        identifier=principal.account.email,
    )


# --- safety profile ---------------------------------------------------------


@router.get(
    "/api/v1/me/profile", response_model=SafetyProfile, summary="The caller's safety profile"
)
async def get_profile(principal: Principal = Depends(require_user)) -> SafetyProfile:
    return SafetyProfile.model_validate(principal.user.safety_profile or {})  # type: ignore[union-attr]


@router.put("/api/v1/me/profile", response_model=SafetyProfile, summary="Save the safety profile")
async def save_profile(
    payload: SafetyProfile,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> SafetyProfile:
    """Shown to the officer handling any of this caller's reports."""
    principal.user.safety_profile = payload.model_dump()  # type: ignore[union-attr]
    db.add(principal.user)
    await db.commit()
    return payload


# --- push notifications -----------------------------------------------------


@router.post(
    "/api/v1/devices/fcm-token",
    response_model=DeviceRegistered,
    summary="Register this phone for push notifications",
)
async def register_device(
    payload: DeviceTokenIn,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> DeviceRegistered:
    await fcm.register_token(db, principal.account.id, **payload.model_dump())
    return DeviceRegistered(fcm_configured=fcm.is_configured())


@router.delete("/api/v1/devices/fcm-token", summary="Stop push notifications to this phone")
async def remove_device(
    token: str = Depends(token_to_remove),
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    await fcm.remove_token(db, principal.account.id, token)
    return {"removed": True}


@router.get(
    "/api/v1/devices/notifications/status",
    response_model=NotificationStatus,
    summary="Whether pushes can reach this caller",
)
async def notification_status(
    principal: Principal = Depends(require_user), db: AsyncSession = Depends(get_db)
) -> NotificationStatus:
    return NotificationStatus(
        fcm_configured=fcm.is_configured(),
        active_tokens=await fcm.active_token_count(db, principal.account.id),
    )


# --- face sign-in -----------------------------------------------------------

MAX_FACE_BYTES = 5 * 1024 * 1024


# One answer for unknown account, no face enrolled, unreadable photo and no match, so the
# endpoint cannot be used to learn who has an account or a face.
FACE_REJECTED = "That face wasn't accepted. Use your passcode."


def _matcher():
    try:
        return face_matcher()
    except FaceUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


async def _face_bytes(photo: UploadFile) -> bytes:
    data = await photo.read(MAX_FACE_BYTES + 1)
    if len(data) > MAX_FACE_BYTES or not (photo.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="Send one JPEG or PNG photo under 5 MB.")
    return data


@router.get("/api/v1/auth/face", summary="Whether this account has face sign-in")
async def face_status(principal: Principal = Depends(require_user)) -> dict[str, bool]:
    return {"enrolled": principal.account.face_id is not None}


@router.post("/api/v1/auth/face", summary="Register this caller's face for sign-in")
async def face_enroll(
    photos: list[UploadFile] = File(...),
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    """Takes the guided scan's photos: straight on, then turned a little each way."""
    if len(photos) != ENROLL_PHOTOS:
        raise HTTPException(
            status_code=400, detail=f"Registering a face takes {ENROLL_PHOTOS} photos."
        )
    images = [await _face_bytes(photo) for photo in photos]
    matcher = _matcher()
    try:
        face_id = await matcher.enroll(principal.account.id, images)
    except FaceError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FaceUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    previous = principal.account.face_id
    principal.account.face_id = face_id
    db.add(
        AuditLog(
            actor_type="USER",
            actor_id=principal.account.id,
            action="FACE_ENROLLED",
            target_type="ACCOUNT",
            target_id=str(principal.account.id),
        )
    )
    try:
        await db.commit()
    except Exception:
        # Nothing points at the new faces; don't leave them in the collection.
        await _forget_quietly(matcher, face_id)
        raise
    # Only now: deleting first would leave the account pointing at no face if the commit failed.
    if previous:
        await _forget_quietly(matcher, previous)
    return {"enrolled": True}


async def _forget_quietly(matcher, face_ref: str) -> None:
    try:
        await matcher.forget(face_ref)
    except (FaceError, FaceUnavailable):
        log.warning("could not remove stored face %s", face_ref)


@router.delete("/api/v1/auth/face", status_code=204, summary="Remove face sign-in")
async def face_remove(
    principal: Principal = Depends(require_user), db: AsyncSession = Depends(get_db)
) -> None:
    if principal.account.face_id:
        try:
            await _matcher().forget(principal.account.face_id)
        except (FaceError, FaceUnavailable) as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        principal.account.face_id = None
        await db.commit()


@router.post("/api/v1/auth/face/login", response_model=LoginResponse, summary="Sign in by face")
async def face_login(
    identifier: str = Form(...),
    photo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> LoginResponse:
    """1:1 check against the face enrolled on `identifier`; the phone remembers which one."""
    # Its own counter: bad photos must not lock the caller out of their passcode too.
    key = "face:" + _require_identifier(identifier)
    _check_lock(key)
    image = await _face_bytes(photo)
    account = await _account_for(db, identifier)
    matcher = _matcher()
    if account is None or account.role != Role.USER or not account.face_id:
        raise _failed(key, FACE_REJECTED)
    try:
        ok = await matcher.matches(account.id, account.face_id, image)
    except FaceError:
        ok = False
    except FaceUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    if not ok:
        raise _failed(key, FACE_REJECTED)
    _failures.pop(key, None)
    if account.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=403, detail="This account has been suspended. Call 112 in an emergency."
        )
    profile = await db.scalar(select(User).where(User.account_id == account.id))
    if profile is None:
        profile = User(account_id=account.id, name=display_name_from(account.email))
        db.add(profile)
        await db.flush()
    account.last_login_at = datetime.now(UTC)
    db.add(
        AuditLog(
            actor_type="USER",
            actor_id=account.id,
            action="FACE_LOGIN",
            target_type="ACCOUNT",
            target_id=str(account.id),
        )
    )
    await db.commit()
    return _signed_in(account, profile, account.email)


# --- reports ----------------------------------------------------------------


# Office and officer names ride along on every report the caller reads, and the
# async session cannot lazy-load them.
WITH_NAMES = select(Report).options(
    selectinload(Report.office), selectinload(Report.assigned_officer)
)


def _responder_distance(report: Report) -> float | None:
    """How far the assigned officer is, from the position their console last sent."""
    officer = report.assigned_officer
    if (
        report.status != ReportStatus.RESPONDING
        or not officer
        or officer.last_latitude is None
        or officer.last_longitude is None
        or not officer.last_location_at
        or datetime.now(UTC) - utc(officer.last_location_at) > timedelta(minutes=10)
    ):
        return None
    # shortcut: measured to where the report was filed, not the caller's latest point.
    km = haversine_km(
        officer.last_latitude,
        officer.last_longitude,
        report.initial_latitude,
        report.initial_longitude,
    )
    return round(km, 1)


MAX_PHOTO_BYTES = 8 * 1024 * 1024


@router.post(
    "/api/v1/reports/{report_id}/photos",
    status_code=status.HTTP_201_CREATED,
    summary="Send responders a photo of the scene",
)
async def upload_photo(
    report_id: str,
    photo: UploadFile = File(...),
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    if report.status in {ReportStatus.RESOLVED, ReportStatus.CANCELLED}:
        raise HTTPException(status_code=409, detail="This report is already closed.")
    data = await photo.read(MAX_PHOTO_BYTES + 1)
    # Trust the bytes, not the client's content type.
    kind = (
        "image/jpeg"
        if data[:3] == b"\xff\xd8\xff"
        else "image/png"
        if data[:8] == b"\x89PNG\r\n\x1a\n"
        else None
    )
    if len(data) > MAX_PHOTO_BYTES or kind is None:
        raise HTTPException(status_code=400, detail="Send one JPEG or PNG photo under 8 MB.")
    folder = settings.upload_dir / "photos"
    folder.mkdir(parents=True, exist_ok=True)
    key = f"{report.public_id}-{uuid.uuid4().hex}.{'jpg' if kind == 'image/jpeg' else 'png'}"
    (folder / key).write_bytes(data)
    db.add(
        ReportHistory(
            report_id=report.id,
            actor_type="USER",
            actor_id=principal.account.id,
            event="PHOTO_ADDED",
            new_status=report.status.value,
            event_metadata={"key": key, "type": kind},
        )
    )
    await db.commit()
    await realtime_hub.office_event(
        report.office_id, {"type": "report.photo", "report_id": report.public_id}
    )
    return {"status": "received"}


MAX_AUDIO_BYTES = 5 * 1024 * 1024
# A case filed now picks up held clips recorded this long before it.
AUDIO_LOOKBACK = timedelta(minutes=10)
# Clips the service called critical stay as long as their alert, so officers can act on them.
CRITICAL_LOOKBACK = audio_analysis.AMBIENT_EXPIRY
OPEN_STATUSES = {
    status_
    for status_ in ReportStatus
    if status_ not in {ReportStatus.RESOLVED, ReportStatus.CANCELLED}
}


def _attach_audio(
    db: AsyncSession, report: Report, actor_id: int, key: str, at: datetime
) -> ReportHistory:
    clip = ReportHistory(
        report_id=report.id,
        actor_type="USER",
        actor_id=actor_id,
        event="AUDIO_ADDED",
        new_status=report.status.value,
        event_metadata={"key": key, "type": "audio/mp4", "recorded_at": at.isoformat()},
    )
    db.add(clip)
    return clip


def _held_for(path: Path) -> timedelta:
    """How long a held clip, or its sidecar, is kept."""
    is_clip = path.suffix == ".m4a"
    scores = audio_analysis.read_sidecar(audio_analysis.sidecar(path) if is_clip else path) or {}
    critical = scores.get("distress_level") == "critical" and not scores.get("dismissed")
    return CRITICAL_LOOKBACK if critical else AUDIO_LOOKBACK


def _drop_expired_held() -> None:
    """Deletes every caller's held clips, and their scores, once no report can claim them."""
    now = datetime.now(UTC).timestamp()
    for path in list((settings.upload_dir / "audio" / "held").glob("*/*")):
        try:
            age = timedelta(seconds=now - path.stat().st_mtime)
            if age > AUDIO_LOOKBACK and age > _held_for(path):
                path.unlink()
                audio_analysis.sidecar(path).unlink(missing_ok=True)
        except FileNotFoundError:  # a sidecar that went with its clip
            continue
        except OSError as exc:
            log.warning("held audio %s could not be removed: %s", path.name, exc)


def _take_sidecar(clip: Path) -> dict | None:
    """A held clip's scores, if it was screened in time. Never in the way of filing a report."""
    path = audio_analysis.sidecar(clip)
    result = audio_analysis.read_sidecar(path)
    if result is None:
        return None
    try:
        path.unlink()
    except OSError:
        return None
    result.pop("dismissed", None)
    return result


@dataclass
class ClaimedAudio:
    keys: set[str] = field(default_factory=set)
    unscored: list[str] = field(default_factory=list)
    # For the worst distressed clip: what consoles and officers' phones are told.
    event: dict | None = None
    push_body: str = ""


async def claim_held_audio(
    db: AsyncSession, report: Report, user_id: int, actor_id: int, only: set[str] | None = None
) -> ClaimedAudio:
    """Moves this caller's recent held clips onto a new case, with the scores of those already
    screened. `only` limits it to those clips. `actor_id` is the caller's account."""
    _drop_expired_held()
    claimed = ClaimedAudio()
    scored: list[tuple[ReportHistory, dict]] = []
    for path in sorted((settings.upload_dir / "audio" / "held" / str(user_id)).glob("*.m4a")):
        if only is not None and path.name not in only:
            continue
        at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        result = _take_sidecar(path)
        path.rename(settings.upload_dir / "audio" / path.name)
        clip = _attach_audio(db, report, actor_id, path.name, at)
        claimed.keys.add(path.name)
        if result is None:
            claimed.unscored.append(path.name)
            continue
        if timing := result.pop("run", None):
            db.add(pipelines.finished_run(report, audio_analysis.PIPELINE, path.name, timing))
        scored.append((clip, result))
    # Worst first: that clip raises the priority, and ten minutes of clips make one alert.
    scored.sort(key=lambda item: item[1].get("distress_score") or 0, reverse=True)
    for clip, result in scored:
        event = audio_analysis.record_scores(db, report, clip, result, claimed.event is not None)
        if event and claimed.event is None:
            claimed.event = event
            claimed.push_body = audio_analysis.push_body(report, result)
    return claimed


@router.post(
    "/api/v1/audio",
    status_code=status.HTTP_201_CREATED,
    summary="Store a chunk of background audio",
)
async def upload_audio(
    background: BackgroundTasks,
    audio: UploadFile = File(...),
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Recorded while the app is open. Goes to the caller's open case, or is held for the next one."""
    data = await audio.read(MAX_AUDIO_BYTES + 1)
    # MPEG-4 audio (AAC in .m4a) from both phones: the `ftyp` box comes first.
    if len(data) > MAX_AUDIO_BYTES or data[4:8] != b"ftyp":
        raise HTTPException(status_code=400, detail="Send one .m4a clip under 5 MB.")
    user_id = principal.user.id  # type: ignore[union-attr]
    key = f"{user_id}-{uuid.uuid4().hex}.m4a"
    report = await db.scalar(
        select(Report)
        .where(Report.user_id == user_id, Report.status.in_(OPEN_STATUSES))
        .order_by(Report.created_at.desc())
        .limit(1)
    )
    folder = settings.upload_dir / "audio"
    if report is None:
        folder = folder / "held" / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / key).write_bytes(data)
    _drop_expired_held()
    if report is None:
        # The session outlives background tasks; waiting to be screened must not pin a connection.
        await db.commit()
        background.add_task(screen_held_audio, user_id, key)
        return {"status": "held"}
    _attach_audio(db, report, principal.account.id, key, datetime.now(UTC))
    await db.commit()
    await realtime_hub.office_event(
        report.office_id, {"type": "report.audio", "report_id": report.public_id}
    )
    background.add_task(analyze_audio, report.public_id, key)
    return {"status": "attached"}


async def _find(db: AsyncSession, report_id: str, user_id: int) -> Report:
    """Accepts either the reference code or the `rpt_<id>` the app was handed."""
    report = None
    if report_id.startswith("rpt_") and report_id[4:].isdigit():
        report = await db.scalar(WITH_NAMES.where(Report.id == int(report_id[4:])))
    if report is None:
        report = await db.scalar(WITH_NAMES.where(Report.reference_code == report_id))
    # The same answer whether it does not exist or belongs to someone else —
    # otherwise this says which report ids are real.
    if report is None or report.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found.")
    return report


@router.post(
    "/api/v1/reports",
    response_model=ReportResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Store a report the app wrote",
)
async def submit_report(
    payload: ReportSubmission,
    response: Response,
    background: BackgroundTasks,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ReportResponse:
    """Turns a document on someone's phone into a dispatchable incident.

    Not a generation endpoint — the prose arrives finished from the device. What
    happens here is validation, routing to a responsible office, persistence,
    and assigning what the client is not allowed to decide: the id, the
    reference code, and the status.

    Resubmitting the same `client_id` returns the existing record with 200
    rather than filing twice. A caller retrying over a bad connection must not
    end up with two incidents.
    """
    user_id = principal.user.id  # type: ignore[union-attr]

    existing = await db.scalar(
        WITH_NAMES.where(Report.user_id == user_id, Report.client_id == payload.client_id)
    )
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return to_app_report(existing)

    # A caller who withheld their location still has to reach someone, so the
    # report is routed from the office's own position rather than refused.
    latitude = payload.latitude
    longitude = payload.longitude
    if latitude is None or longitude is None:
        first_office = await db.scalar(select(Office).where(Office.active.is_(True)))
        if first_office is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No response office is currently available",
            )
        latitude, longitude = first_office.latitude, first_office.longitude

    try:
        route = await routing_service.route(db, latitude, longitude)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No response office is currently available",
        ) from exc

    created_at = payload.created_at
    report = Report(
        user_id=user_id,
        office_id=route.office.id,
        category=payload.category,
        description=payload.summary,
        priority=PRIORITY_BY_SEVERITY[payload.severity],
        initial_latitude=latitude,
        initial_longitude=longitude,
        eta_seconds=route.eta_seconds,
        route_source=route.route_source,
        created_at=created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC),
        reference_code=new_reference_code(),
        client_id=payload.client_id,
        title=payload.title,
        severity=payload.severity,
        situation_analysis=payload.situation_analysis,
        recommended_actions=payload.recommended_actions,
        transcript=payload.transcript,
        labels=payload.labels,
        duration_ms=payload.duration_ms,
        location_label=payload.location_label,
        reporter_name=payload.reporter_name or principal.user.name,  # type: ignore[union-attr]
        source=payload.source,
        generated_by=payload.generated_by,
    )
    db.add(report)
    await db.flush()

    db.add_all(
        [
            ReportHistory(
                report_id=report.id,
                actor_type="USER",
                actor_id=user_id,
                event="REPORT_CREATED",
                new_status=report.status.value,
                event_metadata={"source": payload.source, "generated_by": payload.generated_by},
            ),
            ReportHistory(
                report_id=report.id,
                actor_type="SYSTEM",
                actor_id=None,
                event="OFFICE_ASSIGNED",
                new_status=report.status.value,
                event_metadata={
                    "distance_km": round(route.distance_km, 3),
                    "matched_service_area": route.matched_service_area,
                    "eta_seconds": route.eta_seconds,
                    "route_source": route.route_source,
                    "haversine_office_id": route.haversine_office_id,
                },
            ),
            AuditLog(
                actor_type="USER",
                actor_id=principal.account.id,
                action="REPORT_CREATED",
                target_type="REPORT",
                target_id=report.public_id,
            ),
        ]
    )
    await link_stream(db, report, payload.stream_id, payload.stream_token)
    claimed = await claim_held_audio(db, report, user_id, principal.account.id)
    await db.commit()
    await db.refresh(report)
    await db.refresh(report, ["office", "assigned_officer"])
    audio_analysis.forget_ambient(claimed.keys)

    # The console is listening; this is what puts the report on a screen someone
    # is actually watching.
    await realtime_hub.office_event(
        report.office_id, {"type": "report.created", "report_id": report.public_id}
    )
    if claimed.event:
        await realtime_hub.office_event(report.office_id, claimed.event)
    # First in line: audio scoring below can take minutes, and these run in order.
    background.add_task(
        fcm.notify_office_officers,
        report.office_id,
        f"New {report.severity} report",
        f"{report.reference_code}: {report.title}",
        {"type": "new_report", "report_id": report.public_id},
        duty=("on_duty", "break"),
        channel_id=fcm.EMERGENCY_ALERTS,
    )
    if claimed.event:
        background.add_task(
            audio_analysis.push_distress, report.public_id, report.office_id, claimed.push_body
        )
    if payload.latitude is not None and payload.longitude is not None:
        background.add_task(geocode_report, report.public_id, latitude, longitude)
    for key in claimed.unscored:
        background.add_task(analyze_audio, report.public_id, key)
    await db.commit()  # the refresh opened a transaction; do not hold it through the tasks above
    return to_app_report(report)


@router.get("/api/v1/reports", response_model=ReportListResponse, summary="This caller's reports")
async def list_reports(
    limit: int = Query(default=50, ge=1, le=200),
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ReportListResponse:
    result = await db.scalars(
        WITH_NAMES.where(Report.user_id == principal.user.id)  # type: ignore[union-attr]
        .order_by(Report.created_at.desc())
        .limit(limit)
    )
    return ReportListResponse(reports=[to_app_report(report) for report in result.all()])


@router.get("/api/v1/reports/{report_id}", response_model=ReportResponse, summary="One report")
async def get_report(
    report_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ReportResponse:
    """How the caller watches an officer pick their report up."""
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    response = to_app_report(report)
    rows = await db.scalars(
        select(ReportHistory)
        .where(
            ReportHistory.report_id == report.id,
            ReportHistory.event.in_(
                [
                    "MESSAGE_TO_CALLER",
                    "MESSAGE_FROM_CALLER",
                    "CALLER_SAFE",
                    "PHOTO_REQUESTED",
                    "PHOTO_ADDED",
                ]
            ),
        )
        .order_by(ReportHistory.created_at, ReportHistory.id)
    )
    rows = list(rows)
    response.caller_safe = any(row.event == "CALLER_SAFE" for row in rows)
    photo_events = [row.event for row in rows if row.event.startswith("PHOTO_")]
    response.photo_requested = bool(photo_events) and photo_events[-1] == "PHOTO_REQUESTED"
    response.responder_distance_km = _responder_distance(report)
    rows = [row for row in rows if row.event.startswith("MESSAGE_")]
    response.messages = [
        ResponderMessage(
            text=row.event_metadata.get("text", ""),
            sender=row.event_metadata.get("officer", "Responder"),
            sent_at=utc(row.created_at),
            from_caller=row.event == "MESSAGE_FROM_CALLER",
        )
        for row in rows
    ]
    return response


class CallerReply(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@router.post(
    "/api/v1/reports/{report_id}/messages",
    status_code=status.HTTP_201_CREATED,
    summary="Reply to the responders in writing",
)
async def reply_to_responders(
    report_id: str,
    payload: CallerReply,
    background: BackgroundTasks,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """The caller's half of the text conversation the console starts with /messages."""
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    db.add(
        ReportHistory(
            report_id=report.id,
            actor_type="USER",
            actor_id=principal.account.id,
            event="MESSAGE_FROM_CALLER",
            new_status=report.status.value,
            event_metadata={"text": payload.text.strip(), "officer": principal.user.name},  # type: ignore[union-attr]
        )
    )
    await db.commit()
    await realtime_hub.office_event(
        report.office_id,
        {"type": "report.reply", "report_id": report.public_id, "text": payload.text.strip()},
    )
    officer = report.assigned_officer
    background.add_task(
        fcm.notify_account if officer else fcm.notify_office_officers,
        officer.account_id if officer else report.office_id,
        f"Caller replied on {report.reference_code or 'a report'}",
        payload.text.strip(),
        {"type": "caller_reply", "report_id": report.public_id},
        channel_id=fcm.RESPONDER_MESSAGES,
    )
    return {"status": "sent"}


@router.post(
    "/api/v1/reports/{report_id}/safe",
    status_code=status.HTTP_201_CREATED,
    summary="Tell responders the caller is safe now",
)
async def mark_safe(
    report_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Flags the report; it stays open. An officer decides whether to close it, since a caller
    under threat may be made to press this."""
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    if report.status in {ReportStatus.RESOLVED, ReportStatus.CANCELLED}:
        raise HTTPException(status_code=409, detail="This report is already closed.")
    db.add(
        ReportHistory(
            report_id=report.id,
            actor_type="USER",
            actor_id=principal.account.id,
            event="CALLER_SAFE",
            new_status=report.status.value,
            event_metadata={"officer": principal.user.name},  # type: ignore[union-attr]
        )
    )
    await db.commit()
    await realtime_hub.office_event(
        report.office_id, {"type": "report.safe", "report_id": report.public_id}
    )
    return {"status": "noted"}


# --- after filing: location and live video ---------------------------------
#
# The console's /api/v1 routes do this for the web reporter. These are the same
# handlers behind the app's own ids, so rules, history and audit stay identical.


@router.post(
    "/api/v1/reports/{report_id}/location",
    response_model=LocationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Send the caller's current position",
)
async def update_location(
    report_id: str,
    payload: LocationCreate,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    return await add_location(report.public_id, payload, principal, db)


def _aware(moment: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes even for timezone-aware columns.
    if moment is None or moment.tzinfo:
        return moment
    return moment.replace(tzinfo=UTC)


@router.get(
    "/api/v1/reports/{report_id}/live",
    response_model=StreamState,
    summary="Whether a responder is asking to see the caller live",
)
async def live_status(
    report_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> StreamState:
    """`requested` is true only while a request is unanswered — not once the caller
    has gone live, and not for a request older than their last broadcast."""
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    session = await db.scalar(select(StreamSession).where(StreamSession.report_id == report.id))
    if session is None:
        return StreamState(available=True, active=False, requested=False)
    asked, stopped = _aware(session.requested_at), _aware(session.stopped_at)
    pending = bool(asked) and not session.active and (stopped is None or asked > stopped)
    return StreamState(
        available=True,
        active=session.active,
        requested=pending,
        recording=bool(session.active and session.egress_id),
    )


@router.post(
    "/api/v1/reports/{report_id}/live/start",
    response_model=StreamState,
    summary="Go live after the caller agrees",
)
async def live_start(
    report_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> StreamState:
    """Returns the LiveKit address and a publish token, and starts the server
    recording so the responder's evidence does not depend on anyone pressing record."""
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    if report.status.value in {"RESOLVED", "CANCELLED"}:
        raise HTTPException(status_code=409, detail="This report is no longer active.")
    started = await start_video(report.public_id, principal, db)
    recorded = await record_video(report.public_id, principal, db)
    return started.model_copy(update={"recording": recorded.recording})


@router.post(
    "/api/v1/reports/{report_id}/live/stop",
    response_model=StreamState,
    summary="End the caller's live video",
)
async def live_stop(
    report_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> StreamState:
    report = await _find(db, report_id, principal.user.id)  # type: ignore[union-attr]
    return await stop_video(report.public_id, principal, db)


# --- stations ---------------------------------------------------------------


@router.get(
    "/api/v1/stations/nearby",
    response_model=StationListResponse,
    summary="Response offices around a point",
)
async def nearby_stations(
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    limit: int = Query(default=20, ge=1, le=100),
    _principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> StationListResponse:
    """The same offices reports are routed to, as the app's map draws them.

    `distance_m` is straight-line; the app displays it and computes nothing.
    No phone number is carried on an office, and a wrong number on an emergency
    screen is worse than none, so it is sent empty rather than invented.
    """
    offices = (await db.scalars(select(Office).where(Office.active.is_(True)))).all()
    ranked = sorted(
        ((office, haversine_km(lat, lon, office.latitude, office.longitude)) for office in offices),
        key=lambda item: item[1],
    )
    return StationListResponse(
        stations=[
            StationResponse(
                id=str(office.id),
                name=office.name,
                address=office.address,
                latitude=office.latitude,
                longitude=office.longitude,
                distance_m=int(distance * 1000),
                phone="",
                open_now=True,
                # No office records whether an ISL-trained officer is on duty.
                # False hides the badge; inventing it would tell a Deaf caller
                # they will be understood when nobody has said so.
                sign_language_officer=False,
            )
            for office, distance in ranked[:limit]
        ]
    )


# --- language model ---------------------------------------------------------


@router.post("/api/v1/llm/chat", summary="Proxy a chat completion to NVIDIA NIM")
async def llm_chat(
    payload: dict,
    _principal: Principal = Depends(require_user),
) -> dict:
    """Holds the NIM key server-side so it stops shipping inside the app binary.

    A thin pass-through, deliberately OpenAI-shaped: moving the app onto it is a
    base-URL change and nothing else. Without a key configured this answers 503
    and the app keeps calling NIM directly, which is the state it ships in.
    """
    if not settings.nvidia_nim_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The language model proxy is not configured.",
        )
    payload.setdefault("model", settings.nim_default_model)
    async with httpx.AsyncClient(timeout=settings.nim_timeout_seconds) as client:
        try:
            response = await client.post(
                f"{settings.nim_base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {settings.nvidia_nim_api_key}"},
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The language model could not be reached.",
            ) from exc
    if response.status_code >= 400:
        raise HTTPException(
            status_code=response.status_code,
            detail="The language model rejected the request.",
        )
    return response.json()
