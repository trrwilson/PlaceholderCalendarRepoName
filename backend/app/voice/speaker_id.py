"""Crude household speaker identification (prototype, log-only).

Answers "which enrolled household member does this voice turn sound like?" at a
coarse level — a profile name or ``unknown`` — so a later tool layer can resolve
"my" without the model ever seeing audio. Nothing here acts on the answer yet:
the only caller logs it next to a stored debug capture
(``speaker_id_enabled``, off by default).

Pipeline: WAV → mono 16 kHz → keep the loud (voiced) frames → a 192-d speaker
embedding from an ECAPA-TDNN ONNX graph (provisioned per install, never
committed; see ``docs/speaker-id-prototype.md``) → cosine against each
profile's enrolment centroid. The answer is ``unknown`` unless the best score
clears ``min_score`` *and* beats the runner-up by ``min_margin``; quiet or short
audio is ``unknown`` before any embedding is computed, because far-field speech
and TV embed alike on this array.
"""

from __future__ import annotations

import io
import json
import threading
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np

SAMPLE_RATE = 16_000
UNKNOWN = "unknown"
_FRAME = 400  # 25 ms
_HOP = 160  # 10 ms
# Frames within this many dB of the clip's loud (95th percentile) frames count
# as voiced. Crude, but the clips are short and mostly one talker.
_VOICED_RANGE_DB = 20.0


class Embedder(Protocol):
    def __call__(self, wav: np.ndarray) -> np.ndarray: ...


@dataclass(frozen=True)
class SpeakerGuess:
    label: str
    reason: str  # "match" | "low_score" | "ambiguous" | "too_short" | "too_quiet" | "no_profiles"
    score: float = 0.0
    margin: float = 0.0
    scores: dict[str, float] = field(default_factory=dict)
    voiced_s: float = 0.0
    rms: float = 0.0

    def summary(self) -> str:
        ranked = " ".join(
            f"{k}={v:.2f}" for k, v in sorted(self.scores.items(), key=lambda kv: -kv[1])
        )
        return (
            f"guess={self.label} reason={self.reason} score={self.score:.2f} "
            f"margin={self.margin:.2f} voiced={self.voiced_s:.1f}s rms={self.rms:.3f} {ranked}"
        ).rstrip()


@dataclass(frozen=True)
class Thresholds:
    min_score: float = 0.45
    min_margin: float = 0.10
    min_voiced_s: float = 1.0
    min_rms: float = 0.015


DEFAULT_THRESHOLDS = Thresholds()


def read_wav(data: bytes) -> np.ndarray:
    """Decode a PCM16 WAV to mono float32 at 16 kHz."""
    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV is supported")
        rate, channels = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    x = pcm.astype(np.float32) / 32768.0
    if channels > 1:
        x = x[: len(x) // channels * channels].reshape(-1, channels).mean(axis=1)
    return resample(x, rate, SAMPLE_RATE)


def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """Band-limited resample of a whole (short) clip via the FFT."""
    if src == dst or len(x) == 0:
        return x.astype(np.float32)
    n = int(round(len(x) * dst / src))
    spec = np.fft.rfft(x)
    keep = n // 2 + 1
    out = np.zeros(keep, dtype=spec.dtype)
    m = min(keep, len(spec))
    out[:m] = spec[:m]
    return (np.fft.irfft(out, n) * (n / len(x))).astype(np.float32)


def voiced(x: np.ndarray) -> np.ndarray:
    """The frames of ``x`` within ``_VOICED_RANGE_DB`` of its loud frames."""
    if len(x) < _FRAME:
        return x[:0]
    count = 1 + (len(x) - _FRAME) // _HOP
    idx = np.arange(_FRAME)[None, :] + _HOP * np.arange(count)[:, None]
    energy = 10 * np.log10((x[idx] ** 2).mean(axis=1) + 1e-10)
    keep = energy > np.percentile(energy, 95) - _VOICED_RANGE_DB
    mask = np.repeat(keep, _HOP)
    return x[: len(mask)][mask[: len(x)]]


class OnnxEmbedder:
    """ECAPA-TDNN (fbank front end included) via onnxruntime, loaded lazily."""

    def __init__(self, model_path: str | Path):
        self._path = Path(model_path)
        self._session = None

    def __call__(self, wav: np.ndarray) -> np.ndarray:
        if self._session is None:
            import onnxruntime  # optional; only needed when speaker ID is on

            self._session = onnxruntime.InferenceSession(
                str(self._path), providers=["CPUExecutionProvider"]
            )
        out = self._session.run(None, {"wav": wav[None, :].astype(np.float32)})[0]
        return _unit(out.reshape(-1))


def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


class Profiles:
    """Per-person enrolment centroids, persisted as one JSON file.

    ``{"people": {"travis": {"centroid": [...], "count": 12}, ...}}``
    """

    def __init__(self, centroids: dict[str, np.ndarray], counts: dict[str, int] | None = None):
        self.centroids = {k: _unit(np.asarray(v, dtype=np.float32)) for k, v in centroids.items()}
        self.counts = counts or {}

    @classmethod
    def from_embeddings(cls, embeddings: dict[str, list[np.ndarray]]) -> Profiles:
        people = {k: v for k, v in embeddings.items() if v}
        return cls(
            {k: np.mean([_unit(e) for e in v], axis=0) for k, v in people.items()},
            {k: len(v) for k, v in people.items()},
        )

    @classmethod
    def load(cls, path: str | Path) -> Profiles:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        people = data.get("people", {})
        return cls(
            {k: np.asarray(v["centroid"], dtype=np.float32) for k, v in people.items()},
            {k: int(v.get("count", 0)) for k, v in people.items()},
        )

    def save(self, path: str | Path) -> None:
        people = {
            k: {"centroid": [round(float(x), 6) for x in v], "count": self.counts.get(k, 0)}
            for k, v in self.centroids.items()
        }
        Path(path).write_text(json.dumps({"people": people}, indent=1), encoding="utf-8")


def identify(
    emb: np.ndarray, profiles: Profiles, thresholds: Thresholds = DEFAULT_THRESHOLDS
) -> SpeakerGuess:
    """Best-matching profile, or ``unknown`` when the match is weak or close."""
    if not profiles.centroids:
        return SpeakerGuess(UNKNOWN, "no_profiles")
    e = _unit(emb)
    scores = {k: float(e @ c) for k, c in profiles.centroids.items()}
    ranked = sorted(scores.values(), reverse=True)
    best = max(scores, key=scores.__getitem__)
    margin = ranked[0] - ranked[1] if len(ranked) > 1 else ranked[0]
    if ranked[0] < thresholds.min_score:
        label, reason = UNKNOWN, "low_score"
    elif margin < thresholds.min_margin:
        label, reason = UNKNOWN, "ambiguous"
    else:
        label, reason = best, "match"
    return SpeakerGuess(label, reason, ranked[0], margin, scores)


def identify_audio(
    x: np.ndarray,
    embedder: Embedder,
    profiles: Profiles,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> SpeakerGuess:
    """Gate on voiced length and level, then embed and :func:`identify`."""
    speech = voiced(x)
    voiced_s = len(speech) / SAMPLE_RATE
    rms = float(np.sqrt((speech**2).mean())) if len(speech) else 0.0
    if voiced_s < thresholds.min_voiced_s:
        return SpeakerGuess(UNKNOWN, "too_short", voiced_s=voiced_s, rms=rms)
    if rms < thresholds.min_rms:
        return SpeakerGuess(UNKNOWN, "too_quiet", voiced_s=voiced_s, rms=rms)
    guess = identify(embedder(speech), profiles, thresholds)
    return SpeakerGuess(**{**guess.__dict__, "voiced_s": voiced_s, "rms": rms})


# --- log-only hook on stored debug captures ---------------------------------

_cache: dict[str, object] = {}


def _loaded(settings) -> tuple[Embedder, Profiles] | None:
    """The configured embedder + profiles, reloaded when the profiles file changes."""
    model, profiles_path = (
        Path(settings.speaker_id_model_path),
        Path(settings.speaker_id_profiles_path),
    )
    if not model.is_file() or not profiles_path.is_file():
        return None
    key = f"{model}|{profiles_path}|{profiles_path.stat().st_mtime_ns}"
    if _cache.get("key") != key:
        embedder = _cache.get("embedder")
        if not isinstance(embedder, OnnxEmbedder) or _cache.get("model") != str(model):
            embedder = OnnxEmbedder(model)
        _cache.update(
            key=key, model=str(model), embedder=embedder, profiles=Profiles.load(profiles_path)
        )
    return _cache["embedder"], _cache["profiles"]  # type: ignore[return-value]


def thresholds_from(settings) -> Thresholds:
    return Thresholds(
        min_score=settings.speaker_id_min_score,
        min_margin=settings.speaker_id_min_margin,
        min_voiced_s=settings.speaker_id_min_voiced_s,
        min_rms=settings.speaker_id_min_rms,
    )


def annotate_capture(settings, wav_path: Path) -> SpeakerGuess | None:
    """Guess the speaker of a stored capture; trace it and add it to the sidecar.

    Fails open: any problem (no model, no profiles, bad audio) is a trace line at
    most, never an error for the caller.
    """
    from app.voice.trace import note

    if not settings.speaker_id_enabled:
        return None
    try:
        loaded = _loaded(settings)
        if loaded is None:
            note("speaker: model or profiles missing; skipped")
            return None
        embedder, profiles = loaded
        guess = identify_audio(
            read_wav(wav_path.read_bytes()), embedder, profiles, thresholds_from(settings)
        )
        note(f"speaker: {wav_path.name} {guess.summary()}")
        sidecar = wav_path.with_suffix(".json")
        if sidecar.is_file():
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            meta["speaker"] = {k: v for k, v in guess.__dict__.items()}
            sidecar.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return guess
    except Exception as exc:  # noqa: BLE001 — log-only prototype must never break capture
        note(f"speaker: failed on {wav_path.name}: {exc}")
        return None


# --- live turns (relay) -------------------------------------------------------


def turn_identifier(settings):
    """``(pcm16_mono, sample_rate) -> SpeakerGuess`` for live relay turns, or None.

    None when speaker ID is off or its model / profiles are missing, so the relay
    adds no work and no note.
    """
    if not settings.speaker_id_enabled or (loaded := _loaded(settings)) is None:
        return None
    thresholds = thresholds_from(settings)
    embedder = loaded[0]
    if isinstance(embedder, OnnxEmbedder) and embedder._session is None:
        # Load the model while the person is still talking, not at the answer.
        threading.Thread(
            target=embedder, args=(np.zeros(SAMPLE_RATE, np.float32),), daemon=True
        ).start()

    def identify_pcm(pcm: bytes, sample_rate: int) -> SpeakerGuess:
        loaded = _loaded(settings)
        if loaded is None:
            return SpeakerGuess(UNKNOWN, "no_profiles")
        embedder, profiles = loaded
        x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        return identify_audio(resample(x, sample_rate, SAMPLE_RATE), embedder, profiles, thresholds)

    return identify_pcm


def speaker_note(guess: SpeakerGuess, calendar_names: list[str]) -> str:
    """The system note the relay adds to a turn, naming the speaker (or not).

    A profile label maps to the calendar whose display name starts with it
    ("sarah" -> "Sarah Shapro"); otherwise the label itself, capitalised.
    """
    if guess.label == UNKNOWN:
        return (
            "Speaker note: who is speaking this turn could not be identified. If they "
            "say I, me or my, answer for the household and say whose each item is."
        )
    name = next(
        (n for n in calendar_names if n.lower().split(" ")[0] == guess.label.lower()),
        guess.label.capitalize(),
    )
    first = name.split(" ")[0]
    return (
        f"Speaker note: the person speaking this turn is {first} ({name}'s calendar). "
        f"I, me and my mean {first}: answer from {first}'s events and address them as you."
    )
