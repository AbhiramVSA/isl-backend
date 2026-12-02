import numpy as np
from app.api.audio import RATE, analyze_waveform


class Fake:
    """Stands in for a transformers pipeline; answers by window loudness."""

    def __init__(self, loud, quiet):
        self.loud, self.quiet, self.calls = loud, quiet, 0
        self.model = type("M", (), {"config": type("C", (), {"_name_or_path": "fake"})()})()

    def __call__(self, inputs, **kwargs):
        self.calls += 1
        raw = inputs["raw"]
        return self.loud if np.abs(raw).max() > 0.5 else self.quiet


def test_scores_peak_over_windows_and_skip_silence():
    silence = np.zeros(10 * RATE, np.float32)
    shout = np.full(10 * RATE, 0.8, np.float32)
    models = {
        "sounds": Fake([{"label": "Screaming", "score": 0.7}, {"label": "Music", "score": 0.9}],
                       [{"label": "Silence", "score": 0.99}]),
        "emotion": Fake([{"label": "fearful", "score": 0.6}, {"label": "calm", "score": 0.1}], []),
        "speech": Fake({"text": " help "}, {"text": ""}),
    }
    out = analyze_waveform(np.concatenate([silence, shout]), models)
    assert out["scream"] == 0.7 and out["sounds"] == {"Screaming": 0.7}
    assert out["fear"] == 0.6
    assert models["emotion"].calls == 1  # the silent window was not scored for emotion
    assert out["transcript"] == "help" and out["seconds"] == 20.0


def test_silent_clip_has_no_transcript():
    models = {"sounds": Fake([], []), "emotion": Fake([], []), "speech": Fake({"text": "Thank you."}, {"text": "Thank you."})}
    out = analyze_waveform(np.zeros(5 * RATE, np.float32), models)
    assert out == {**out, "scream": 0.0, "fear": 0.0, "transcript": ""}
    assert models["speech"].calls == 0
