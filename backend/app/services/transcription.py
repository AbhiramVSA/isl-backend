from __future__ import annotations

import time
from pathlib import Path

import httpx

from app.core.config import settings

from .isl_recognition import transcribe_video as transcribe_with_safety_model

# The app's home screen asks on every visit; the answer only needs to be fresh
# enough to warn someone before they start signing.
_STATUS_TTL_SECONDS = 15.0
_status_cache: tuple[float, bool, str | None] | None = None


async def model_status() -> tuple[bool, str | None]:
    """Whether the separate ISL recognition service is up with a model loaded.

    Returns ``(ready, reason)``; ``reason`` is shown to the caller when not ready.
    """
    global _status_cache
    now = time.monotonic()
    if _status_cache and now - _status_cache[0] < _STATUS_TTL_SECONDS:
        return _status_cache[1], _status_cache[2]

    base = settings.isl_recognition_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"{base}/api/health")
        body = response.json()
        models = body.get("models") or {}
        ready = (
            response.status_code == 200
            and body.get("status") == "ok"
            and any(isinstance(model, dict) and model.get("loaded") for model in models.values())
        )
        reason = None if ready else "The sign recognition model is not loaded."
    except (httpx.HTTPError, ValueError, AttributeError):
        ready, reason = False, "The sign recognition service can't be reached."

    _status_cache = (now, ready, reason)
    return ready, reason


async def transcribe_video(video_path: Path) -> dict:
    return await transcribe_with_safety_model(video_path)
