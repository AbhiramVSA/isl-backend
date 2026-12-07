from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db import SessionLocal, get_db
from app.dependencies import Principal, require_officer, require_user
from app.models import Report, ReportHistory, ReportMedia, StreamSession
from app.services import pipelines
from app.services.realtime import realtime_hub
from app.services.recordings import recording_file
from app.services.reports import get_report
from app.services.transcription import transcribe_video


class Alternative(BaseModel):
    word: str
    confidence: float = Field(ge=0, le=1)


class TranscribedWord(BaseModel):
    word: str
    confidence: float = Field(ge=0, le=1)
    start_seconds: float
    end_seconds: float
    alternatives: list[Alternative]
    # Recognition backends may attach textual metadata (for example a
    # confidence status) alongside numeric landmark measurements.
    landmarks: dict[str, float | int | str]


class SignTranscription(BaseModel):
    transcript: str
    words: list[TranscribedWord]
    model: str


router = APIRouter(tags=["Sign transcription"])
SIGN_PIPELINE = "sign"
LIVE_RECORDING = "live-recording"  # the id the officer video list gives the live-video recording
ALLOWED_VIDEO_TYPES = {"video/mp4", "video/webm", "video/quicktime"}
VIDEO_SUFFIXES = {"video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov"}


@router.get("/officer/transcription/model", include_in_schema=False)
async def get_holistic_model(
    _principal: Principal = Depends(require_officer),
) -> StreamingResponse:
    # The .task bundle lives in the isl-recognition-safety service, which
    # downloads it from Google storage via scripts/download_models.py and
    # serves it at GET /models/holistic_landmarker.task. Proxy it so this
    # repo never stores a duplicate 13 MB binary.
    url = settings.isl_recognition_url.rstrip("/") + "/models/holistic_landmarker.task"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            upstream = await client.get(url)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="The landmark model is not installed.") from exc
    if upstream.status_code != 200:
        raise HTTPException(status_code=503, detail="The landmark model is not installed.")

    async def body():
        async with (
            httpx.AsyncClient(timeout=60.0) as client,
            client.stream("GET", url) as response,
        ):
            async for chunk in response.aiter_bytes(1 << 16):
                yield chunk

    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post(
    "/reports/{public_id}/transcription",
    response_model=SignTranscription,
    summary="Transcribe the user's saved emergency video",
)
async def transcribe_saved_video(
    public_id: str,
    principal: Principal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> SignTranscription:
    report = await get_report(db, public_id)
    if not principal.user or report.user_id != principal.user.id:
        raise HTTPException(status_code=403, detail="You do not have access to this recording.")
    return await transcribe_report_video(public_id, LIVE_RECORDING, ("USER", principal.user.id))


async def _video_path(db: AsyncSession, report: Report, video_id: str) -> Path:
    """The file behind a video id from the officer video list."""
    if video_id == LIVE_RECORDING:
        session = await db.scalar(select(StreamSession).where(StreamSession.report_id == report.id))
        if not session or not session.recording_key:
            raise HTTPException(
                status_code=409, detail="No saved video is available for transcription."
            )
        if session.active:
            raise HTTPException(
                status_code=409, detail="End the video before starting transcription."
            )
        recording = await recording_file(session.recording_key)
        if recording is None:
            raise HTTPException(
                status_code=409,
                detail="The saved video is still being prepared. Try again in a moment.",
            )
        return recording
    media_id = video_id.removeprefix("upload-")
    media = await db.get(ReportMedia, int(media_id)) if media_id.isdigit() else None
    if media is None or media.report_id != report.id or media.media_type != "video":
        raise HTTPException(status_code=404, detail="Video not found")
    path = settings.upload_dir / media.storage_key
    if not path.is_file():
        raise HTTPException(status_code=404, detail="The video file is missing on the server.")
    return path


async def transcribe_report_video(
    public_id: str, video_id: str, actor: tuple[str, int | None]
) -> SignTranscription:
    """Transcribes one of a report's videos as a tracked pipeline run."""

    async def work() -> SignTranscription:
        async with SessionLocal() as db:
            path = await _video_path(db, await get_report(db, public_id), video_id)
        result = SignTranscription.model_validate(await transcribe_video(path))
        async with SessionLocal() as db:
            report = await get_report(db, public_id)
            db.add(
                ReportHistory(
                    report_id=report.id,
                    actor_type=actor[0],
                    actor_id=actor[1],
                    event="SIGN_TRANSCRIBED",
                    new_status=report.status.value,
                    event_metadata={**result.model_dump(mode="json"), "video": video_id},
                )
            )
            await db.commit()
            office_id = report.office_id
        await realtime_hub.office_event(
            office_id, {"type": "transcription.ready", "report_id": public_id}
        )
        return result

    return await pipelines.run(public_id, SIGN_PIPELINE, video_id, work, actor)


@router.post(
    "/officer/transcription",
    response_model=SignTranscription,
    summary="Try to transcribe a signing clip",
)
async def create_transcription(
    video: UploadFile = File(...),
    _principal: Principal = Depends(require_officer),
) -> SignTranscription:
    if video.content_type not in ALLOWED_VIDEO_TYPES:
        raise HTTPException(status_code=415, detail="Upload an MP4, WebM, or QuickTime video.")

    suffix = VIDEO_SUFFIXES[video.content_type]
    temp_path: Path | None = None
    total = 0
    try:
        with NamedTemporaryFile(suffix=suffix, delete=False) as temporary:
            temp_path = Path(temporary.name)
            while chunk := await video.read(1024 * 1024):
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise HTTPException(status_code=413, detail="The signing clip is too large.")
                temporary.write(chunk)
        if total == 0:
            raise HTTPException(status_code=422, detail="The signing clip is empty.")
        return SignTranscription.model_validate(await transcribe_video(temp_path))
    finally:
        await video.close()
        if temp_path:
            temp_path.unlink(missing_ok=True)
