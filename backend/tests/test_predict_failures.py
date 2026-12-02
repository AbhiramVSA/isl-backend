"""How /app/api/v1/predict and the recogniser client behave when recognition fails."""

from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from app.api import mobile
from app.services import isl_recognition

CLIP = {"file": ("clip.mp4", b"\x00" * 2048, "video/mp4")}


def _words(confidence: float):
    async def fake(_path):
        return {"words": [{"word": "help", "confidence": confidence}]}

    return fake


async def test_low_confidence_word_is_unknown(client, monkeypatch):
    monkeypatch.setattr(mobile, "transcribe_video", _words(0.12))
    body = (await client.post("/app/api/v1/predict", files=CLIP)).json()
    assert body["label"] == "Unknown"


async def test_confident_word_is_returned(client, monkeypatch):
    monkeypatch.setattr(mobile, "transcribe_video", _words(0.9))
    body = (await client.post("/app/api/v1/predict", files=CLIP)).json()
    assert body["label"] == "help"


async def test_forgotten_job_fails_fast_with_503(tmp_path: Path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"job_id": "j1"})
        return httpx.Response(404, json={"detail": "unknown job"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        isl_recognition.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(isl_recognition.settings, "isl_recognition_timeout_seconds", 5.0)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00" * 2048)
    with pytest.raises(HTTPException) as caught:
        await isl_recognition.transcribe_video(clip)
    assert caught.value.status_code == 503
