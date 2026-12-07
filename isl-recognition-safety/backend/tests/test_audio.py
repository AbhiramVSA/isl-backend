import io
import shutil
import subprocess
import threading
import wave

import numpy as np
import pytest
from app import main
from app.api import audio
from app.api.audio import RATE, analyze_waveform, extract_distress_keywords, score_distress
from app.config import settings
from fastapi.testclient import TestClient

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


class Fake:
    """Stands in for a transformers pipeline; answers by window loudness."""

    def __init__(self, loud, quiet=None):
        self.loud, self.quiet, self.calls = loud, loud if quiet is None else quiet, 0
        self.model = type("M", (), {"config": type("C", (), {"_name_or_path": "fake"})()})()

    def __call__(self, inputs, **kwargs):
        self.calls += 1
        raw = inputs["raw"]
        answer = self.loud if np.abs(raw).max() > 0.5 else self.quiet
        if isinstance(answer, Exception):
            raise answer
        return answer


def fakes(**override):
    return {
        "sounds": Fake([{"label": "Screaming", "score": 0.7}, {"label": "Music", "score": 0.9}],
                       [{"label": "Silence", "score": 0.99}]),
        "emotion": Fake([{"label": "fearful", "score": 0.6}, {"label": "calm", "score": 0.1}], []),
        "speech": Fake({"text": " Help me, he has a knife! ", "chunks": [{"language": "english"}]}, {"text": ""}),
        **override,
    }


def silence(seconds):
    return np.zeros(int(seconds * RATE), np.float32)


def shout(seconds):
    return np.full(int(seconds * RATE), 0.8, np.float32)


def wav(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes((samples * 32767).astype("<i2").tobytes())
    return buf.getvalue()


@pytest.fixture
def client(monkeypatch):
    """The real app without its lifespan (no model registry), starting from a cold audio pipeline."""
    for name in ("_models", "_load_errors", "_infer_errors", "_retry_at"):
        monkeypatch.setattr(audio, name, {})
    monkeypatch.setattr(audio, "_last_inference_ms", None)
    monkeypatch.setattr(audio, "_build", lambda task, name: pytest.fail("loaded a real model"))
    return TestClient(main.app)


def build_from(monkeypatch, models):
    """Serve `models` in load order (sounds, emotion, speech); an exception fails that load."""
    by_name = {name: models[key] for key, (_, name) in audio._specs().items()}
    built = []

    def build(task, name):
        built.append(name)
        if isinstance(by_name[name], Exception):
            raise by_name[name]
        return by_name[name]

    monkeypatch.setattr(audio, "_build", build)
    return built


def post(client, data):
    return client.post("/api/audio/analyze", files={"file": ("clip.wav", data, "audio/wav")})


# ---- analysis ----


def test_scream_fear_and_words_are_critical():
    models = fakes()
    out = analyze_waveform(np.concatenate([silence(10), shout(10)]), models)

    assert out["scream"] == 0.7 and out["sounds"] == {"Screaming": 0.7}
    assert out["fear"] == 0.6 and out["emotion"] == {"fearful": 0.6, "calm": 0.1}
    assert out["transcript"] == "Help me, he has a knife!" and out["language"] == "english"
    assert out["seconds"] == 20.0 and out["models"] == {"sounds": "fake", "emotion": "fake", "speech": "fake"}
    assert out["keywords"] == ["help", "knife"] and out["keyword_score"] == 1.0
    assert out["distress_score"] == 1.0 and out["distress_level"] == "critical"
    assert out["triggers"] == ["scream", "fear", "keyword:help", "keyword:knife"]
    assert out["voiced_seconds"] == pytest.approx(10, abs=0.03) and out["speech_ratio"] == pytest.approx(0.5, abs=0.002)
    assert out["peak_db"] == -1.9 and out["avg_rms"] == pytest.approx(0.8 / 2**0.5, abs=1e-3)
    assert out["model_errors"] == {}

    assert [(w["start_s"], w["end_s"], w["voiced"]) for w in out["windows"]] == [
        (0.0, 5.0, False), (5.0, 10.0, False), (10.0, 15.0, True), (15.0, 20.0, True)]
    assert out["windows"][0] == {"start_s": 0.0, "end_s": 5.0, "rms": 0.0, "db": -80.0, "voiced": False, "scream": 0.0,
                                 "fear": 0.0, "top_sound": "Silence", "top_sound_score": 0.99}
    assert out["windows"][3] == {"start_s": 15.0, "end_s": 20.0, "rms": 0.8, "db": -1.9, "voiced": True, "scream": 0.7,
                                 "fear": 0.6, "top_sound": "Music", "top_sound_score": 0.9}
    assert models["emotion"].calls == 2  # the silent windows were not scored for emotion


def test_silent_clip_skips_emotion_and_speech():
    models = fakes(speech=Fake({"text": "Help me"}))  # Whisper invents words on silence
    out = analyze_waveform(silence(5), models)
    assert out == {**out, "scream": 0.0, "fear": 0.0, "emotion": {}, "transcript": "", "language": None, "keywords": [],
                   "voiced_seconds": 0.0, "speech_ratio": 0.0, "peak_db": -80.0, "avg_rms": 0.0,
                   "distress_score": 0.0, "distress_level": "none", "triggers": [], "model_errors": {}}
    assert models["emotion"].calls == models["speech"].calls == 0


@pytest.mark.parametrize(("seconds", "ends"), [(0.001, [0.0]), (0.3, [0.3]), (5.0, [5.0]), (5.2, [5.2]), (5.5, [5.0, 5.5])])
def test_windows_cover_the_whole_clip(seconds, ends):
    seen = []

    class Sounds(Fake):
        def __call__(self, inputs, **kwargs):
            seen.append(len(inputs["raw"]))
            return super().__call__(inputs, **kwargs)

    out = analyze_waveform(shout(seconds), fakes(sounds=Sounds([])))
    assert [w["end_s"] for w in out["windows"]] == ends
    assert min(seen) >= RATE // 2  # the models reject clips of a few milliseconds
    assert out["windows"][0]["top_sound"] is None


def test_short_quiet_cry_still_counts_as_voiced():
    clip = silence(5)
    clip[: int(0.3 * RATE)] = 0.02  # the whole window's RMS is 0.005, under the silence level
    models = fakes()
    assert analyze_waveform(clip, models)["windows"][0]["voiced"] is True
    assert models["emotion"].calls == 1


def test_sobbing_is_not_reported_as_a_scream():
    out = analyze_waveform(shout(2), fakes(sounds=Fake([{"label": "Crying, sobbing", "score": 0.4}]),
                                           emotion=Fake([]), speech=Fake({"text": ""})))
    assert out["scream"] == 0.4 and out["triggers"] == ["sound:Crying, sobbing"]


@pytest.mark.parametrize(("signals", "level"), [
    ((0.0, 0.0, 0.0, 0.0), "none"),
    ((0.0, 0.0, 1.0, 0.0), "none"),      # anger alone is not distress
    ((0.1, 0.0, 0.0, 0.0), "low"),
    ((0.2, 0.0, 0.0, 0.0), "elevated"),  # the quietest real scream
    ((0.35, 0.0, 0.0, 0.0), "critical"),
    ((0.0, 0.5, 0.0, 0.0), "elevated"),
    ((0.0, 1.0, 0.0, 0.0), "elevated"),  # the emotion model alone never says critical
    ((0.0, 0.0, 0.0, 0.3), "low"),       # "stop"
    ((0.0, 0.0, 0.0, 0.8), "elevated"),  # "help"
    ((0.0, 0.0, 0.0, 1.0), "critical"),  # "save me"
    ((0.2, 0.5, 0.0, 0.8), "critical"),
])
def test_distress_levels(signals, level):
    score, got = score_distress(*signals)
    assert got == level and 0.0 <= score <= 1.0


# ---- keywords ----


@pytest.mark.parametrize(("text", "expected"), [
    ("HELP! Call the police.", {"help", "police"}),
    ("There's a fire, we are trapped", {"fire", "trapped"}),
    ("I can’t breathe", {"can't breathe"}),
    ("bachao bachao, koi madad karo, aag lagi hai", {"save me", "help", "fire"}),
    ("us par hamla hua, chot lagi hai", {"attack", "hurt"}),
    ("बचाओ! मेरी मदद करो।", {"save me", "help"}),
    ("वहाँ आग लगी है। उसके पास चाकू है", {"fire", "knife"}),
    ("मैं फँस गया हूँ, मुझे छोड़ो", {"trapped", "let me go"}),
    ("nannu kapadandi, naaku sahayam kavali", {"save me", "help"}),
    ("rakshinchandi", {"save me"}),
    ("కాపాడండి! నాకు సహాయం కావాలి, పోలీసులను పిలవండి.", {"save me", "help", "police"}),
    ("రక్షించండి, మంటలు", {"save me", "fire"}),
    ("कापादंदी नाकु सहायं कावाली", {"save me", "help"}),  # Whisper small's spelling of Telugu speech
])
def test_keywords_in_three_languages(text, expected):
    keywords, score = extract_distress_keywords(text)
    assert set(keywords) == expected and len(keywords) == len(expected)
    assert 0.0 < score <= 1.0


@pytest.mark.parametrize("text", [
    "", "...", "That was helpful, he got fired", "The gunpowder exhibit is unstoppable", "meri dadi ghar par hai",
    "मददगार लोग",  # "helpful people": the word goes on after मदद
    "కత్తిరించు",  # "to cut with scissors": starts with the word for knife
])
def test_parts_of_words_are_not_keywords(text):
    assert extract_distress_keywords(text) == ([], 0.0)


@pytest.mark.parametrize(("text", "language"), [("మంటలు", "telugu"), ("आग", "hindi"), ("fire", None)])
def test_language_falls_back_to_script(text, language):
    speech = Fake({"text": text, "chunks": [{"language": None, "text": text}]})
    assert analyze_waveform(shout(1), fakes(speech=speech))["language"] == language


# ---- one broken model ----


def test_failing_model_leaves_the_other_signals():
    out = analyze_waveform(shout(10), fakes(emotion=Fake(RuntimeError("out of memory"))))
    assert out["model_errors"] == {"emotion": "RuntimeError: out of memory"}
    assert out["fear"] == 0.0 and out["emotion"] == {}
    assert out["scream"] == 0.7 and out["keywords"] == ["help", "knife"] and out["distress_level"] == "critical"


@needs_ffmpeg
def test_model_that_cannot_load_is_reported_and_not_retried_at_once(client, monkeypatch):
    models = fakes(speech=OSError("no network"))
    built = build_from(monkeypatch, models)
    for _ in range(2):
        out = post(client, wav(shout(2)))
        assert out.status_code == 200
        assert out.json()["model_errors"] == {"speech": "OSError: no network"}
        assert out.json()["scream"] == 0.7 and set(out.json()["models"]) == {"sounds", "emotion"}
    assert len(built) == 3
    health = client.get("/api/audio/health").json()
    assert health["status"] == "degraded"
    assert health["models"]["speech"] == {"name": settings.audio_speech_model, "loaded": False, "error": "OSError: no network"}

    audio._retry_at.clear()
    build_from(monkeypatch, fakes())
    assert post(client, wav(shout(2))).json()["model_errors"] == {}
    assert client.get("/api/audio/health").json()["status"] == "ready"


@needs_ffmpeg
def test_503_only_when_no_model_loads(client, monkeypatch):
    build_from(monkeypatch, dict.fromkeys(("sounds", "emotion", "speech"), OSError("no network")))
    response = post(client, wav(shout(1)))
    assert response.status_code == 503 and "no network" in response.json()["detail"]


# ---- health ----


def test_health_is_cold_and_loads_nothing(client, monkeypatch):
    expected = {
        "status": "cold",
        "device": "cpu",
        "models": {
            "sounds": {"name": settings.audio_sound_model, "loaded": False, "error": None},
            "emotion": {"name": settings.audio_emotion_model, "loaded": False, "error": None},
            "speech": {"name": settings.audio_speech_model, "loaded": False, "error": None},
        },
        "last_inference_ms": None,
    }
    monkeypatch.setattr(audio, "_cuda", lambda: False)
    assert client.get("/api/audio/health").json() == expected


def test_app_health_keeps_its_own_status_and_adds_audio(client, monkeypatch):
    monkeypatch.setattr(main.state, "health", lambda: {"status": "ok", "models": {"hwgat": {"loaded": True}}})
    body = client.get("/api/health").json()
    assert body["status"] == "ok" and set(body["models"]) == {"hwgat"}
    assert body["audio"]["status"] == "cold"


@needs_ffmpeg
def test_health_follows_inference(client, monkeypatch):
    models = fakes(emotion=Fake(RuntimeError("boom")))
    build_from(monkeypatch, models)
    post(client, wav(shout(1)))
    body = client.get("/api/audio/health").json()
    assert body["status"] == "degraded" and isinstance(body["last_inference_ms"], int)
    assert body["models"]["emotion"] == {"name": settings.audio_emotion_model, "loaded": True, "error": "RuntimeError: boom"}

    post(client, wav(silence(1)))  # does not run the emotion model, so it proves nothing
    assert client.get("/api/audio/health").json()["status"] == "degraded"
    models["emotion"].loud = []
    post(client, wav(shout(1)))
    assert client.get("/api/audio/health").json()["status"] == "ready"


def test_warm_up_and_health_do_not_wait_for_a_slow_load(client, monkeypatch):
    release = threading.Event()
    loading = threading.Event()

    def slow(task, name):
        loading.set()
        assert release.wait(10)
        return Fake([])

    monkeypatch.setattr(audio, "_build", slow)
    thread = audio.warm_up()
    try:
        assert thread.daemon and loading.wait(10)
        assert client.get("/api/audio/health").json()["status"] == "cold"
    finally:
        release.set()
        thread.join(10)
    assert client.get("/api/audio/health").json()["status"] == "ready"


@pytest.mark.parametrize("preload", [True, False])
def test_startup_warms_up_only_when_asked(monkeypatch, preload):
    calls = []
    monkeypatch.setattr(main.state, "startup", lambda: None)
    monkeypatch.setattr(main.state, "health", lambda: {"status": "ok", "device": "cpu", "llm": None, "models": {}})
    monkeypatch.setattr(audio, "warm_up", lambda: calls.append(1))
    monkeypatch.setattr(settings, "audio_preload", preload)
    with TestClient(main.app):
        assert len(calls) == preload


# ---- uploads ----


def test_rejects_empty_and_oversized_uploads(client, monkeypatch):
    assert post(client, b"").status_code == 400
    monkeypatch.setattr(settings, "audio_max_mb", 1)
    response = post(client, b"x" * (1024 * 1024 + 1))
    assert response.status_code == 400 and "under 1 MB" in response.json()["detail"]
    assert client.post("/api/audio/analyze").status_code == 422


@needs_ffmpeg
@pytest.mark.parametrize("data", [b"not audio at all", b"#EXTM3U\n#EXTINF:1,\n/etc/hosts\n#EXT-X-ENDLIST\n", wav(silence(0))])
def test_rejects_files_without_audio(client, data):
    assert post(client, data).status_code == 400


@needs_ffmpeg
def test_decodes_long_phone_m4a(tmp_path):
    """The index sits at the end of the file, out of reach when ffmpeg reads a pipe."""
    clip = tmp_path / "clip.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=30:a=0.3", "-c:a", "aac", "-b:a", "256k", str(clip)],
                   check=True, stdin=subprocess.DEVNULL)
    data = clip.read_bytes()
    assert data.find(b"moov") > data.find(b"mdat")
    assert len(audio._decode(data)) / RATE == pytest.approx(30, abs=0.1)


@needs_ffmpeg
def test_float_wav_with_nan_is_cleaned(tmp_path):
    raw = np.array([np.nan, np.inf, -5.0, 0.25] * RATE, "<f4").tobytes()
    done = subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "1", "-i", "-", "-c:a", "pcm_f32le",
                           "-f", "wav", "-"], input=raw, capture_output=True, check=True)
    samples = audio._decode(done.stdout)
    assert np.isfinite(samples).all() and np.abs(samples).max() <= 1.0
