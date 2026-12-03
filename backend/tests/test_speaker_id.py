import io
import json
import wave

import numpy as np

from app.config import Settings
from app.voice import speaker_id
from app.voice.speaker_id import (
    UNKNOWN,
    Profiles,
    identify,
    identify_audio,
    read_wav,
    resample,
    voiced,
)


def _wav(x: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _tone(seconds: float, amp: float, rate: int = 16000) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


PROFILES = Profiles({"travis": np.array([1.0, 0, 0]), "sarah": np.array([0, 1.0, 0])})


def test_identify_matches_clear_winner():
    guess = identify(np.array([0.9, 0.1, 0.1]), PROFILES)
    assert (guess.label, guess.reason) == ("travis", "match")
    assert guess.margin > 0.5


def test_identify_is_unknown_when_weak_or_close():
    assert identify(np.array([0.2, 0.1, 1.0]), PROFILES).reason == "low_score"
    close = identify(np.array([0.7, 0.68, 0.1]), PROFILES)
    assert (close.label, close.reason) == (UNKNOWN, "ambiguous")


def test_identify_without_profiles_is_unknown():
    assert identify(np.ones(3), Profiles({})).reason == "no_profiles"


def test_quality_gate_runs_before_embedding():
    def boom(_):  # the gate must short-circuit before the model
        raise AssertionError("embedded")

    assert identify_audio(_tone(0.5, 0.3), boom, PROFILES).reason == "too_short"
    assert identify_audio(_tone(3.0, 0.005), boom, PROFILES).reason == "too_quiet"


def test_identify_audio_embeds_only_voiced_audio():
    seen = {}

    def embed(x):
        seen["n"] = len(x)
        return np.array([1.0, 0, 0])

    x = np.concatenate([np.zeros(32000, np.float32), _tone(2.0, 0.3)])
    guess = identify_audio(x, embed, PROFILES)
    assert guess.label == "travis"
    assert abs(guess.voiced_s - 2.0) < 0.1 and seen["n"] < 40000


def test_voiced_drops_silence():
    x = np.concatenate([np.zeros(16000, np.float32), _tone(1.0, 0.3)])
    assert abs(len(voiced(x)) - 16000) < 800


def test_read_wav_resamples_24k_to_16k():
    x = read_wav(_wav(_tone(1.5, 0.5, 24000), 24000))
    assert len(x) == 24000
    spectrum = np.abs(np.fft.rfft(x))
    assert abs(np.argmax(spectrum) * 16000 / len(x) - 220) < 2
    assert len(resample(np.ones(10, np.float32), 16000, 16000)) == 10


def test_profiles_round_trip(tmp_path):
    p = Profiles.from_embeddings(
        {"travis": [np.array([2.0, 0, 0]), np.array([0, 2.0, 0])], "sarah": []}
    )
    p.save(tmp_path / "p.json")
    back = Profiles.load(tmp_path / "p.json")
    assert set(back.centroids) == {"travis"} and back.counts == {"travis": 2}
    assert np.allclose(back.centroids["travis"], [0.7071, 0.7071, 0], atol=1e-3)


def test_annotate_capture_writes_sidecar_and_fails_open(tmp_path, monkeypatch):
    model = tmp_path / "m.onnx"
    model.write_bytes(b"x")
    PROFILES.save(tmp_path / "p.json")
    settings = Settings(
        speaker_id_enabled=True,
        speaker_id_model_path=str(model),
        speaker_id_profiles_path=str(tmp_path / "p.json"),
    )
    monkeypatch.setattr(speaker_id.OnnxEmbedder, "__call__", lambda self, x: np.array([0, 1.0, 0]))
    speaker_id._cache.clear()
    wav = tmp_path / "c.wav"
    wav.write_bytes(_wav(_tone(2.0, 0.3), 16000))
    (tmp_path / "c.json").write_text("{}")
    assert speaker_id.annotate_capture(settings, wav).label == "sarah"
    assert json.loads((tmp_path / "c.json").read_text())["speaker"]["label"] == "sarah"

    wav.write_bytes(b"not a wav")
    assert speaker_id.annotate_capture(settings, wav) is None


def test_annotate_capture_is_a_no_op_when_disabled(tmp_path):
    disabled = Settings(speaker_id_enabled=False)
    assert speaker_id.annotate_capture(disabled, tmp_path / "x.wav") is None
