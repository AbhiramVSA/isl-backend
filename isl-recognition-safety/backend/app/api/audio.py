"""Distress cues in a short caller audio clip: screams and crying, a fearful voice, and the words.

Models (Hugging Face, loaded on first request or at startup with ISL_AUDIO_PRELOAD, CPU is enough
for 30 s clips). Each one loads and runs on its own, so a broken model only removes its own signal:
- AST fine-tuned on AudioSet: sound events such as Screaming, Shout, Crying.
- wav2vec2 fine-tuned for 7 voice emotions, including fearful. Trained on acted
  English speech, so treat its score as a hint, not a verdict.
- Whisper small: transcript, language detected per clip. Weak on Telugu, which it often writes
  in Devanagari letters.
"""
from __future__ import annotations

import logging
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from typing import Any

import numpy as np
from fastapi import APIRouter, File, HTTPException, UploadFile

from ..config import settings

log = logging.getLogger(__name__)
router = APIRouter()

RATE = 16_000
MIN_WINDOW = RATE // 2  # a shorter tail joins the window before it; a shorter clip is zero-padded for the models
FRAME = RATE * 30 // 1000  # voice activity is measured in 30 ms frames
DISTRESS_SOUNDS = {"Screaming", "Shout", "Yell", "Crying, sobbing", "Whimper", "Wail, moan", "Gasp"}
SCREAM_SOUNDS = {"Screaming", "Shout", "Yell"}
QUIET_RMS = 0.01  # below this audio is silence: emotion and speech models only guess on it
MIN_VOICED_S = 0.25  # a short cry can leave a whole window's RMS under QUIET_RMS
MIN_DB = -80.0

# AST scores are independent probabilities: real screams scored 0.25-0.58, plain speech 0.001.
SCREAM_TRIGGER = 0.2
SCREAM_FULL = 0.5
FEAR_TRIGGER = 0.5
FEAR_CAP = 0.65  # under "critical": the emotion model alone never decides that
LEVELS = ((0.7, "critical"), (0.4, "elevated"), (0.15, "low"))

# Only demuxers that read nothing but the file itself (no HLS or concat playlists).
AUDIO_FORMATS = "mov,mp4,m4a,3gp,aac,mp3,wav,w64,ogg,flac,matroska,webm,amr,aiff,caf,au"

# Canonical English keyword -> (weight, phrases). Phrases match whole words after _normalize().
# Romanized words that are also everyday words in another language (Telugu "dadi", attack, is
# Hindi for grandmother) are only listed inside a longer phrase.
DISTRESS_KEYWORDS: dict[str, tuple[float, tuple[str, ...]]] = {
    "help": (0.8, (
        "help", "madad", "madat", "maddad", "sahayata", "sahayam", "saayam",
        "मदद", "सहायता", "సహాయం", "సహాయము", "సాయం", "సహాయపడండి", "सहायं")),
    "save me": (1.0, (
        "save me", "save us", "rescue me", "rescue us", "bachao", "bachaao", "bachaiye", "bacha lo",
        "kapadandi", "kaapadandi", "kapadu", "kaapadu", "rakshinchandi", "rakshinchu",
        "बचाओ", "बचाइए", "बचाइये", "बचा लो", "కాపాడండి", "కాపాడు", "కాపాడండీ", "రక్షించండి", "రక్షించు",
        "कापाडंडी", "कापादंदी")),
    "police": (0.6, ("police", "pulis", "polisulu", "पुलिस", "पोलिस", "పోలీస్", "పోలీసు", "పోలీసులు", "పోలీసులను", "పోలీసులకు")),
    "ambulance": (0.7, ("ambulance", "ambulence", "एंबुलेंस", "एम्बुलेंस", "ऐम्बुलेंस", "అంబులెన్స్", "అంబులెన్సు", "అంబులెన్స్ను")),
    "emergency": (0.7, (
        "emergency", "aapatkal", "apatkal", "atyavasaram", "इमरजेंसी", "इमर्जेंसी", "आपातकाल", "आपातकालीन",
        "అత్యవసరం", "అత్యవసర", "ఎమర్జెన్సీ")),
    "fire": (0.7, (
        "fire", "aag", "nippu", "mantalu", "agni pramadam",
        "आग", "నిప్పు", "మంటలు", "అగ్ని ప్రమాదం", "అగ్నిప్రమాదం")),
    "bleeding": (0.8, (
        "bleeding", "blood", "khoon", "khun", "raktham", "raktam", "raktasravam",
        "खून", "రక్తం", "రక్తస్రావం")),
    "hurt": (0.5, (
        "hurt", "hurts", "hurting", "injured", "injury", "wounded", "chot", "zakhmi", "ghayal", "dard ho raha",
        "gayam", "gaayam", "debba tagilindi", "debbalu", "noppi",
        "चोट", "जख्मी", "घायल", "दर्द", "గాయం", "గాయాలు", "గాయమైంది", "దెబ్బ", "దెబ్బలు", "నొప్పి")),
    "attack": (0.8, (
        "attack", "attacked", "attacking", "attacker", "hitting me", "beating me", "hamla", "humla", "maar rahe",
        "maar raha", "mat maro", "daadi chestunnaru", "dadi chestunnaru", "dadi chesaru", "kodutunnaru", "kottakandi",
        "हमला", "मार रहे", "मार रहा", "मत मारो", "దాడి", "కొడుతున్నారు", "కొడుతున్నాడు", "కొట్టకండి")),
    "kill": (1.0, (
        "kill me", "kill us", "killing me", "going to kill", "murder", "maar dalega", "maar dalenge", "maar dega",
        "jaan se maar", "champestadu", "champestaru", "champutaru",
        "मार डालेगा", "मार डालेंगे", "मार देगा", "जान से मार", "हत्या", "చంపేస్తాడు", "చంపేస్తారు", "చంపుతారు", "హత్య")),
    "kidnapping": (1.0, (
        "kidnap", "kidnapped", "kidnapping", "kidnapper", "kidnappers", "abducted", "abduction", "apaharan", "agwa",
        "apaharana", "अपहरण", "अगवा", "किडनैप", "అపహరణ", "కిడ్నాప్")),
    "rape": (1.0, ("rape", "raped", "raping", "balatkar", "atyacharam", "बलात्कार", "रेप", "అత్యాచారం", "మానభంగం")),
    "weapon": (0.8, ("weapon", "weapons", "hathiyar", "hathiyaar", "ayudham", "aayudham", "हथियार", "ఆయుధం", "ఆయుధాలు")),
    "knife": (0.9, (
        "knife", "knives", "stabbed", "stabbing", "chaku", "chaaku", "chakku", "katti", "kathi",
        "चाकू", "చాకు", "కత్తి", "కత్తితో")),
    "gun": (0.9, (
        "gun", "guns", "pistol", "gunshot", "shooting", "bandook", "banduk", "goli maar", "goli chali", "goli lagi",
        "tupaki", "thupaki", "बंदूक", "बन्दूक", "पिस्तौल", "गोली मार", "गोली चली", "गोली लगी", "తుపాకీ", "తుపాకి", "తుపాకీతో")),
    "stop": (0.3, (
        "stop", "ruko", "roko", "aapandi", "रुको", "रोको", "रुक जाओ", "ఆపండి", "ఆపు", "ఆగండి")),
    "let me go": (0.8, (
        "let me go", "let go of me", "leave me alone", "dont touch me", "chhodo mujhe", "chodo mujhe", "mujhe chhodo",
        "mujhe chodo", "chhod do", "chod do", "vadileyandi", "vadilipettandi", "nannu vadulu", "nannu vadileyi",
        "मुझे छोड़ो", "छोड़ो मुझे", "छोड़ दो", "వదిలేయండి", "వదిలిపెట్టండి", "నన్ను వదులు", "నన్ను వదిలేయ్")),
    "danger": (0.6, ("danger", "dangerous", "khatra", "khatre", "pramadam", "pramadamlo", "खतरा", "खतरे", "ప్రమాదం", "ప్రమాదంలో")),
    "accident": (0.6, ("accident", "crash", "durghatna", "एक्सीडेंट", "ऐक्सिडेंट", "दुर्घटना", "యాక్సిడెంట్", "రోడ్డు ప్రమాదం")),
    "trapped": (0.8, (
        "trapped", "stuck inside", "locked in", "locked inside", "phas gaya", "phas gayi", "phas gaye", "fas gaya",
        "fas gayi", "phansa", "chikkukunnanu", "chikkukunnam", "irukkupoyanu",
        "फंस गया", "फंस गई", "फंस गयी", "फंस गए", "फस गया", "फस गई", "చిక్కుకున్నాను", "చిక్కుకున్నాం", "చిక్కుకుపోయాను", "ఇరుక్కుపోయాను")),
    "can't breathe": (0.9, (
        "cant breathe", "cannot breathe", "can not breathe", "saans nahi", "sans nahi", "oopiri aadatam ledu",
        "oopiri adatledu", "सांस नहीं", "ఊపిరి ఆడటం లేదు", "ఊపిరి ఆడట్లేదు")),
}

_load_lock = threading.Lock()  # one loader at a time; held through downloads, so never taken by health()
_lock = threading.Lock()  # guards the state below, held only for quick reads and writes
_models: dict[str, Any] = {}
_load_errors: dict[str, str] = {}
_infer_errors: dict[str, str] = {}
_retry_at: dict[str, float] = {}
_last_inference_ms: int | None = None
RETRY_S = 30.0  # a model that failed to load is not tried again on every request


def _specs() -> dict[str, tuple[str, str]]:
    return {
        "sounds": ("audio-classification", settings.audio_sound_model),
        "emotion": ("audio-classification", settings.audio_emotion_model),
        "speech": ("automatic-speech-recognition", settings.audio_speech_model),
    }


def _error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _device() -> str:
    return "cuda" if settings.device != "cpu" and _cuda() else "cpu"


def _cuda() -> bool:
    import torch

    return torch.cuda.is_available()


def _build(task: str, name: str) -> Any:
    from transformers import pipeline

    return pipeline(task, model=name, device=_device())


def _load() -> tuple[dict[str, Any], dict[str, str]]:
    """Load whatever is missing. Returns the loaded models and the load error of each other one."""
    with _load_lock:
        for key, (task, name) in _specs().items():
            with _lock:
                if key in _models or time.monotonic() < _retry_at.get(key, 0.0):
                    continue
            try:
                model = _build(task, name)
            except Exception as exc:  # missing weights, no network on first start, out of memory
                log.exception("audio model %s (%s) failed to load", key, name)
                with _lock:
                    _load_errors[key] = _error(exc)
                    _retry_at[key] = time.monotonic() + RETRY_S
            else:
                with _lock:
                    _models[key] = model
                    _load_errors.pop(key, None)
        with _lock:
            return dict(_models), dict(_load_errors)


def warm_up() -> threading.Thread:
    """Load the models in the background. A daemon thread, so it delays neither startup nor exit."""
    thread = threading.Thread(target=_load, name="audio-warmup", daemon=True)
    thread.start()
    return thread


def health() -> dict[str, Any]:
    """Current state only: never loads a model and never waits for one that is loading."""
    with _lock:
        loaded, errors, last_ms = set(_models), {**_infer_errors, **_load_errors}, _last_inference_ms
    specs = _specs()
    return {
        "status": "degraded" if errors else "ready" if loaded >= specs.keys() else "cold",
        "device": _device(),
        "models": {k: {"name": name, "loaded": k in loaded, "error": errors.get(k)} for k, (_, name) in specs.items()},
        "last_inference_ms": last_ms,
    }


def _decode(data: bytes) -> np.ndarray:
    """Mono 16 kHz samples in [-1, 1]. Phone .m4a files keep their index at the end, which ffmpeg
    cannot reach when a clip of more than a few seconds is piped in, so it gets a real file."""
    with tempfile.NamedTemporaryFile(suffix=".audio") as clip:
        clip.write(data)
        clip.flush()
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", AUDIO_FORMATS,
               "-i", clip.name, "-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"]
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("decoding took too long") from exc
    if out.returncode and not out.stdout:
        raise ValueError("not a readable audio file")
    audio = np.frombuffer(out.stdout[: len(out.stdout) // 4 * 4], np.float32)
    return np.clip(np.nan_to_num(audio), -1.0, 1.0)  # float WAVs can hold NaN, which JSON cannot


def _normalize(text: str) -> str:
    """Lower-case words separated by single spaces, with the spelling variants Whisper mixes removed."""
    text = unicodedata.normalize("NFC", text.casefold())
    text = re.sub("['\u2019\u2018`\u093c\u200b-\u200d\ufeff]", "", text)  # apostrophes, nukta, zero-width joiners
    text = text.replace("\u0901", "\u0902")  # chandrabindu -> anusvara
    # \w misses Indic vowel signs, so both blocks are listed (minus the danda full stops).
    return " ".join(re.findall(r"[\w\u0900-\u0963\u0966-\u097f\u0c00-\u0c7f]+", text))


_PHRASES = {key: [f" {_normalize(p)} " for p in phrases] for key, (_, phrases) in DISTRESS_KEYWORDS.items()}


def extract_distress_keywords(transcript: str) -> tuple[list[str], float]:
    """English names of the emergency phrases said in English, Hindi or Telugu (either script),
    and a 0-1 score: the strongest phrase, plus 0.1 for each other one. Negation is not understood."""
    text = f" {_normalize(transcript)} "
    found = [key for key, phrases in _PHRASES.items() if any(p in text for p in phrases)]
    if not found:
        return [], 0.0
    score = max(DISTRESS_KEYWORDS[key][0] for key in found) + 0.1 * (len(found) - 1)
    return found, round(min(1.0, score), 3)


def score_distress(scream: float, fear: float, negative: float, keyword_score: float) -> tuple[float, str]:
    """Independent signals add up (1 minus the product of what each leaves open), then map to a level.
    Anger and disgust only nudge the score: on their own they stay at "none"."""
    signals = (min(1.0, scream / SCREAM_FULL), min(FEAR_CAP, 0.8 * fear), 0.7 * keyword_score, 0.1 * negative)
    score = round(1.0 - float(np.prod([1.0 - s for s in signals])), 3)
    return score, next((name for floor, name in LEVELS if score >= floor), "none")


def _rms(audio: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))


def _db(level: float) -> float:
    return round(min(0.0, max(MIN_DB, 20 * float(np.log10(max(level, 1e-9))))), 1)


def _voiced_seconds(audio: np.ndarray) -> float:
    """Time above the silence level. Energy only: loud noise counts as well as speech."""
    starts = np.arange(0, len(audio), FRAME)
    sizes = np.diff(np.append(starts, len(audio)))
    power = np.add.reduceat(np.square(audio, dtype=np.float64), starts) / sizes
    return float(sizes[power >= QUIET_RMS**2].sum()) / RATE


def _split(audio: np.ndarray) -> list[tuple[int, int]]:
    size = settings.audio_window_seconds * RATE
    starts = list(range(0, len(audio), size))
    if len(starts) > 1 and len(audio) - starts[-1] < MIN_WINDOW:
        starts.pop()
    return list(zip(starts, [*starts[1:], len(audio)]))


def _language(speech: Any, out: dict[str, Any], audio: np.ndarray, transcript: str) -> str | None:
    """Whisper's language name, such as "hindi". The pipeline leaves it empty in some transformers
    4.x releases, so ask the model directly, and fall back to the script of the transcript."""
    for chunk in out.get("chunks") or []:
        if chunk.get("language"):
            return chunk["language"]
    if hasattr(speech.model, "detect_language"):
        try:
            from transformers.models.whisper.tokenization_whisper import LANGUAGES

            features = speech.feature_extractor(audio, sampling_rate=RATE, return_tensors="pt").input_features
            token = speech.model.detect_language(features.to(speech.model.device, speech.model.dtype))
            code = speech.tokenizer.decode(token).strip("<|>")
            return LANGUAGES.get(code, code) or None
        except Exception:  # the transcript is still good without it
            log.warning("language detection failed", exc_info=True)
    if re.search("[\u0c00-\u0c7f]", transcript):
        return "telugu"
    return "hindi" if re.search("[\u0900-\u0963\u0966-\u097f]", transcript) else None


def analyze_waveform(audio: np.ndarray, models: dict[str, Any], load_errors: dict[str, str] | None = None) -> dict[str, Any]:
    """Score one clip with whichever models are given. A missing or failing model leaves its scores
    at 0 and its reason in `model_errors`."""
    errors = {k: (load_errors or {}).get(k, "not loaded") for k in _specs() if k not in models}

    def run(key: str, samples: np.ndarray, **kwargs: Any) -> Any:
        if key not in models:
            return None
        padded = np.pad(samples, (0, max(0, MIN_WINDOW - len(samples))))
        try:
            return models[key]({"raw": padded, "sampling_rate": RATE}, **kwargs)
        except Exception as exc:
            log.exception("audio model %s failed", key)
            errors.setdefault(key, _error(exc))
            return None

    # Peak per label across windows: one scream or frightened sentence matters even in a calm clip.
    sounds: dict[str, float] = {}
    emotion: dict[str, float] = {}
    windows: list[dict[str, Any]] = []
    for start, end in _split(audio):
        w = audio[start:end]
        rms = _rms(w)
        voiced = rms >= QUIET_RMS or _voiced_seconds(w) >= MIN_VOICED_S
        heard = {h["label"]: float(h["score"]) for h in run("sounds", w, top_k=20) or []}
        distress = {k: v for k, v in heard.items() if k in DISTRESS_SOUNDS}
        felt = {h["label"]: float(h["score"]) for h in (run("emotion", w, top_k=None) if voiced else None) or []}
        for peaks, scores in ((sounds, distress), (emotion, felt)):
            for label, score in scores.items():
                peaks[label] = max(peaks.get(label, 0.0), score)
        top = max(heard, key=heard.__getitem__, default=None)
        windows.append({
            "start_s": round(start / RATE, 2),
            "end_s": round(end / RATE, 2),
            "rms": round(rms, 4),
            "db": _db(rms),
            "voiced": voiced,
            "scream": round(max(distress.values(), default=0.0), 3),
            "fear": round(felt.get("fearful", felt.get("fear", 0.0)), 3),
            "top_sound": top,
            "top_sound_score": round(heard[top], 3) if top else 0.0,
        })

    transcript, language, translated = "", None, ""
    first_voiced = next((w for w in windows if w["voiced"]), None)
    if first_voiced:
        # Without the n-gram limit Whisper can loop on Telugu: 4 s of speech took 23 s and gave no words.
        out = run("speech", audio, chunk_length_s=30, return_language=True,
                  generate_kwargs={"task": "transcribe", "no_repeat_ngram_size": 6})
        transcript = out["text"].strip() if out else ""
        if transcript:
            language = _language(models["speech"], out, audio[int(first_voiced["start_s"] * RATE):], transcript)

    scream = round(max(sounds.values(), default=0.0), 3)
    fear = round(emotion.get("fearful", emotion.get("fear", 0.0)), 3)
    negative = max(emotion.get(k, 0.0) for k in ("angry", "anger", "disgust", "disgusted"))
    keywords, keyword_score = extract_distress_keywords(transcript)
    # Non-English scripts (especially Telugu in Devanagari) can miss native spelling variants;
    # run a Whisper translate pass to catch English distress keywords when not already high-confidence.
    if first_voiced and transcript and language and language.lower() not in {"english", "en"} and keyword_score < 0.8:
        tr_out = run("speech", audio, chunk_length_s=30,
                     generate_kwargs={"task": "translate", "no_repeat_ngram_size": 6})
        translated = tr_out["text"].strip() if tr_out else ""
        if translated:
            tr_keywords, _ = extract_distress_keywords(translated)
            merged = list(dict.fromkeys([*keywords, *tr_keywords]))
            if merged:
                keywords = merged
                score = max(DISTRESS_KEYWORDS[key][0] for key in merged) + 0.1 * (len(merged) - 1)
                keyword_score = round(min(1.0, score), 3)
    distress_score, distress_level = score_distress(scream, fear, negative, keyword_score)

    triggers = [f"keyword:{k}" for k in keywords]
    if fear >= FEAR_TRIGGER:
        triggers.insert(0, "fear")
    if scream >= SCREAM_TRIGGER:
        loudest = max(sounds, key=sounds.__getitem__)
        triggers.insert(0, "scream" if loudest in SCREAM_SOUNDS else f"sound:{loudest}")

    voiced_seconds = _voiced_seconds(audio)
    return {
        "scream": scream,
        "fear": fear,
        "sounds": {k: round(v, 3) for k, v in sorted(sounds.items(), key=lambda kv: -kv[1])},
        "emotion": {k: round(v, 3) for k, v in sorted(emotion.items(), key=lambda kv: -kv[1])},
        "transcript": transcript,
        "language": language,
        "keywords": keywords,
        "keyword_score": keyword_score,
        "distress_score": distress_score,
        "distress_level": distress_level,
        "triggers": triggers,
        "seconds": round(len(audio) / RATE, 1),
        "voiced_seconds": round(voiced_seconds, 2),
        "speech_ratio": round(voiced_seconds * RATE / len(audio), 3),
        "peak_db": _db(float(np.abs(audio).max())),
        "avg_rms": round(_rms(audio), 4),
        "windows": windows,
        "models": {k: getattr(m.model.config, "_name_or_path", "") for k, m in models.items()},
        "model_errors": errors,
    }


def _record(result: dict[str, Any], models: dict[str, Any], ms: int) -> None:
    """Keep what health() reports. Silent clips skip emotion and speech, so they say nothing about those two."""
    global _last_inference_ms
    ran = set(models) if any(w["voiced"] for w in result["windows"]) else {"sounds"} & set(models)
    with _lock:
        _last_inference_ms = ms
        for key in ran:
            if key in result["model_errors"]:
                _infer_errors[key] = result["model_errors"][key]
            else:
                _infer_errors.pop(key, None)


@router.get("/api/audio/health")
def audio_health() -> dict[str, Any]:
    return health()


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
    models, load_errors = _load()
    if not models:
        raise HTTPException(503, "Audio models unavailable: " + "; ".join(f"{k}: {v}" for k, v in load_errors.items()))
    started = time.perf_counter()
    result = analyze_waveform(audio, models, load_errors)
    _record(result, models, round((time.perf_counter() - started) * 1000))
    return result
