"""Wake-word cascade, stage 1: candidate logging and temporary capture.

The kiosk's openWakeWord detector reports every score episode that peaks at or
above ``wake_candidate_threshold`` (``POST /api/voice/wake/candidate``), fired
or not. Each becomes one ``wake: candidate`` trace line; while
``wake_candidate_capture_until`` is in the future its ~2.5 s of audio is also
written as a 16 kHz WAV, the labelled corpus for the stage-2 verifier
(docs/wake-word-cascade-plan.md). Nothing here changes what activates a turn.
"""

from __future__ import annotations

import base64
import binascii
import json
import wave
from datetime import datetime
from pathlib import Path

from app.config import Settings
from app.models import WakeCandidate
from app.voice.trace import note

_SAMPLE_RATE = 16_000
_CLIP_SECONDS = 2.5  # the frontend's CANDIDATE_CLIP_SECONDS


def capture_active(until: str, now: datetime | None = None) -> bool:
    """True while ``wake_candidate_capture_until`` (local ISO time) is in the future."""
    if not until:
        return False
    try:
        return (now or datetime.now()) < datetime.fromisoformat(until)
    except ValueError:
        return False


def write_clip(directory: Path, label: str, pcm: bytes, keep: int) -> Path:
    """Write one clip as a 16 kHz mono WAV and prune the oldest beyond ``keep``."""
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    path = directory / f"{stamp}-{label}.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(_SAMPLE_RATE)
        out.writeframes(pcm)
    if keep > 0:
        for old in sorted(directory.glob("*.wav"))[:-keep]:
            old.unlink(missing_ok=True)
            old.with_suffix(".json").unlink(missing_ok=True)
    return path


def record_candidate(
    settings: Settings, candidate: WakeCandidate, *, privacy_locked: bool = False
) -> Path | None:
    """Trace one candidate and, while the capture window is open, save its audio
    (with a JSON sidecar of the XVF3800 telemetry, when that is polling: the
    summary plus the raw per-poll series, timed relative to the candidate)."""
    telemetry, series = None, None
    if settings.wake_xvf_telemetry:
        from app.voice.xvf_telemetry import candidate_window

        window = candidate_window(_CLIP_SECONDS)
        if window:
            telemetry, series = window
    xvf = f" xvf={json.dumps(telemetry, separators=(',', ':'))}" if telemetry else ""
    note(
        f"wake: candidate provider={candidate.provider} peak={candidate.peak:.3f} "
        f"threshold={candidate.threshold:.2f} fired={'YES' if candidate.fired else 'no'}{xvf}"
    )
    if privacy_locked or not candidate.pcm:
        return None
    if not capture_active(settings.wake_candidate_capture_until):
        return None
    try:
        pcm = base64.b64decode(candidate.pcm, validate=True)
    except (binascii.Error, ValueError):
        return None
    pcm = pcm[: len(pcm) // 2 * 2]
    label = f"{round(candidate.peak * 100):03d}-{'fired' if candidate.fired else 'cand'}"
    try:
        path = write_clip(
            Path(settings.wake_candidate_capture_dir),
            label,
            pcm,
            settings.wake_candidate_capture_keep,
        )
        if telemetry:
            path.with_suffix(".json").write_text(
                json.dumps({"xvf": telemetry, "samples": series}, indent=1)
            )
        return path
    except OSError as exc:
        note(f"wake: candidate capture failed: {exc}")
        return None
