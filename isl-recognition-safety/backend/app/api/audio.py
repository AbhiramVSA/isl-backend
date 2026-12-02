"""Distress cues in a short caller audio clip: screams and crying, a fearful voice, and the words.

Models (Hugging Face, loaded on first request, CPU is enough for 30 s clips):
- AST fine-tuned on AudioSet: sound events such as Screaming, Shout, Crying.
- wav2vec2 fine-tuned for 7 voice emotions, including fearful. Trained on acted
  English speech, so treat its score as a hint, not a verdict.
- Whisper small: transcript, language detected per clip.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np
from fastapi import APIRouter, File, HTTPException, UploadFile

from ..config import settings

log = logging.getLogger(__name__)
router = APIRouter()

RATE = 16_000
WINDOW = 10 * RATE  # AST reads at most ~10 s, so longer clips are scored window by window
DISTRESS_SOUNDS = {"Screaming", "Shout", "Yell", "Crying, sobbing", "Whimper", "Wail, moan", "Gasp"}
QUIET_RMS = 0.01  # below this a window is silence: emotion and speech models only guess on it

_lock = threading.Lock()
_models: dict[str, Any] = {}


def _load() -> dict[str, Any]:
    with _lock:
        if not _models:
            from transformers import pipeline

            device = "cuda" if settings.device != "cpu" and _cuda() else "cpu"
            _models["sounds"] = pipeline("audio-classification", model=settings.audio_sound_model, device=device)
            _models["emotion"] = pipeline("audio-classification", model=settings.audio_emotion_model, device=device)
            _models["speech"] = pipeline("automatic-speech-recognition", model=settings.audio_speech_model, device=device)
        return _models


def _cuda() -> bool:
    import torch

    return torch.cuda.is_available()


def _decode(data: bytes) -> np.ndarray:
    from transformers.pipelines.audio_utils import ffmpeg_read

    return ffmpeg_read(data, RATE)


def analyze_waveform(audio: np.ndarray, models: dict[str, Any]) -> dict[str, Any]:
    windows = [audio[i : i + WINDOW] for i in range(0, len(audio), WINDOW)]
    windows = [w for w in windows if len(w) >= RATE // 2] or [audio]
    voiced = [w for w in windows if float(np.sqrt(np.mean(w**2))) >= QUIET_RMS]

    sounds: dict[str, float] = {}
    for w in windows:
        for hit in models["sounds"]({"raw": w, "sampling_rate": RATE}, top_k=20):
            if hit["label"] in DISTRESS_SOUNDS:
                sounds[hit["label"]] = max(sounds.get(hit["label"], 0.0), float(hit["score"]))

    # Peak per emotion across voiced windows: one frightened sentence matters even in a calm clip.
    emotion: dict[str, float] = {}
    for w in voiced:
        for hit in models["emotion"]({"raw": w, "sampling_rate": RATE}, top_k=None):
            emotion[hit["label"]] = max(emotion.get(hit["label"], 0.0), float(hit["score"]))

    transcript = ""
    if voiced:
        out = models["speech"]({"raw": audio, "sampling_rate": RATE}, chunk_length_s=30, generate_kwargs={"task": "transcribe"})
        transcript = out["text"].strip()

    return {
        "scream": round(max(sounds.values(), default=0.0), 3),
        "fear": round(emotion.get("fearful", emotion.get("fear", 0.0)), 3),
        "sounds": {k: round(v, 3) for k, v in sorted(sounds.items(), key=lambda kv: -kv[1])},
        "emotion": {k: round(v, 3) for k, v in sorted(emotion.items(), key=lambda kv: -kv[1])},
        "transcript": transcript,
        "seconds": round(len(audio) / RATE, 1),
        "models": {k: getattr(m.model.config, "_name_or_path", "") for k, m in models.items()},
    }


@router.post("/api/audio/analyze")
def analyze_audio(file: UploadFile = File(...)) -> dict[str, Any]:
    """Sync on purpose: FastAPI runs it in a worker thread, so inference does not block the loop."""
    data = file.file.read(settings.audio_max_mb * 1024 * 1024 + 1)
    if not data or len(data) > settings.audio_max_mb * 1024 * 1024:
        raise HTTPException(400, f"Send one audio clip under {settings.audio_max_mb} MB.")
    try:
        audio = _decode(data)
    except ValueError as exc:
        raise HTTPException(400, f"Could not decode audio: {exc}") from exc
    if len(audio) == 0:
        raise HTTPException(400, "The clip has no audio.")
    try:
        models = _load()
    except Exception as exc:  # missing weights, no network on first start, out of memory
        log.exception("audio models failed to load")
        raise HTTPException(503, f"Audio models unavailable: {exc}") from exc
    return analyze_waveform(audio, models)
