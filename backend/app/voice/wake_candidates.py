"""Wake-word cascade, stage 1: candidate logging and temporary capture.

The kiosk's openWakeWord detector reports every score episode that peaks at or
above ``wake_candidate_threshold`` (``POST /api/voice/wake/candidate``), fired
or not. Each becomes one ``wake: candidate`` trace line; while
``wake_candidate_capture_until`` is in the future its ~2.5 s of audio is also
written as a 16 kHz WAV, the labelled corpus for the stage-2 verifier
(docs/wake-word-cascade-plan.md). Nothing here changes what activates a turn.

Each clip is ``<local stamp>-<score×100>-<fired|cand>[-<candidate id>].wav``
with a JSON sidecar: ``xvf`` / ``samples`` (XVF3800 telemetry, when polling),
``scores`` (the episode's per-frame detector scores), ``gate`` (the
``wake_gate`` verdict on a fire: decision, reasons, speaking), ``provenance``
(model file + hash, provider, thresholds, gate config, local + UTC time) and,
later, ``label`` (``app/voice/wake_labels.py``). The candidate id is minted by
the kiosk and also lands in the turn's debug capture, so the two join directly.

Retention keeps at most ``wake_candidate_capture_keep`` clips, deleting in this
order: unlabelled ``cand`` clips before labelled ones, lowest score first, then
oldest first. Never deleted: ``fired`` clips, clips with a human label, and
clips auto-labelled ``probable_miss`` or ``likely_false`` — so the directory can
exceed the cap when everything left is one of those.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import wave
from collections import OrderedDict
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import Settings
from app.models import WakeCandidate
from app.voice.trace import note
from app.voice.wake_labels import find_sidecar, read_sidecar, sidecar_lock, write_sidecar

_SAMPLE_RATE = 16_000
_CLIP_SECONDS = 2.5  # the frontend's CANDIDATE_CLIP_SECONDS
_KEEP_LABELS = {"probable_miss", "likely_false"}
# The kiosk serves the wake model from frontend/public (wake_word_model_path is a URL path).
_FRONTEND_PUBLIC = Path(__file__).resolve().parents[3] / "frontend" / "public"

# Gate verdicts by candidate id, for a verdict that arrives before its clip is written.
_verdicts: OrderedDict[str, dict[str, Any]] = OrderedDict()


def capture_active(until: str, now: datetime | None = None) -> bool:
    """True while ``wake_candidate_capture_until`` (local ISO time) is in the future."""
    if not until:
        return False
    try:
        return (now or datetime.now()) < datetime.fromisoformat(until)
    except ValueError:
        return False


def clip_info(path: Path) -> tuple[float, bool]:
    """(score, fired) from a clip's filename; old names have no id suffix."""
    parts = path.stem.split("-")
    try:
        score = int(parts[3]) / 100
    except (IndexError, ValueError):
        score = 0.0
    return score, parts[4:5] == ["fired"]


def prune(directory: Path, keep: int) -> None:
    """Delete clips beyond ``keep`` in the order the module docstring gives."""
    if keep <= 0:
        return
    wavs = sorted(directory.glob("*.wav"))
    excess = len(wavs) - keep
    if excess <= 0:
        return
    prunable = []
    for path in wavs:
        score, fired = clip_info(path)
        label = read_sidecar(path.with_suffix(".json")).get("label") or {}
        if fired or label.get("human") or label.get("auto") in _KEEP_LABELS:
            continue
        prunable.append((bool(label), score, path.name, path))
    for *_, path in sorted(prunable)[:excess]:
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)


def write_clip(directory: Path, label: str, pcm: bytes, keep: int) -> Path:
    """Write one clip as a 16 kHz mono WAV and prune beyond ``keep``."""
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    path = directory / f"{stamp}-{label}.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(_SAMPLE_RATE)
        out.writeframes(pcm)
    prune(directory, keep)
    return path


@lru_cache(maxsize=4)
def model_identity(model_path: str) -> dict[str, str | None]:
    """The wake model's file name and a short SHA-256 of its bytes (None when the
    file is not on this machine). Hashed once per path."""
    name = Path(model_path).name
    for candidate in (Path(model_path), _FRONTEND_PUBLIC / model_path.lstrip("/")):
        try:
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()[:12]
        except OSError:
            continue
        return {"file": name, "sha256": digest}
    return {"file": name, "sha256": None}


def provenance(
    settings: Settings, candidate: WakeCandidate, telemetry: dict[str, Any] | None
) -> dict[str, Any]:
    from app.voice.wake_gate import gate_config

    now = datetime.now(UTC)
    out: dict[str, Any] = {
        "model": model_identity(settings.wake_word_model_path),
        "provider": candidate.provider,
        "threshold": candidate.threshold,
        "candidate_threshold": settings.wake_candidate_threshold,
        "gate": gate_config(settings),
        "captured_at": now.astimezone().replace(tzinfo=None).isoformat(timespec="milliseconds"),
        "captured_at_utc": now.isoformat(timespec="milliseconds"),
    }
    if telemetry:
        # The array settings that shape the audio, as far as telemetry reads them
        # (AGC gain; the beam mode is not read back).
        out["xvf"] = {k: telemetry[k] for k in ("agc_gain_min", "agc_gain_max") if k in telemetry}
    return out


def attach_verdict(
    settings: Settings, candidate_id: str, decision: str, reasons: list[str], speaking: bool
) -> None:
    """Record a fire's gate verdict in its clip's sidecar (or hold it until the
    clip is written). A reject is also labelled as such."""
    gate = {"decision": decision, "reasons": reasons, "speaking": speaking}
    _verdicts[candidate_id] = gate
    while len(_verdicts) > 64:
        _verdicts.popitem(last=False)
    directory = Path(settings.wake_candidate_capture_dir)
    with sidecar_lock:
        path = find_sidecar(directory, candidate_id) if directory.is_dir() else None
        if path is not None:
            data = read_sidecar(path)
            _apply_gate(data, gate)
            write_sidecar(path, data)


def _apply_gate(data: dict[str, Any], gate: dict[str, Any]) -> None:
    data["gate"] = gate
    if gate["decision"] == "reject" and not data.get("label"):
        data["label"] = {"auto": "unknown", "signals": ["gate-reject"], "source": "auto"}


def record_candidate(
    settings: Settings, candidate: WakeCandidate, *, privacy_locked: bool = False
) -> Path | None:
    """Trace one candidate and, while the capture window is open, save its audio
    with the JSON sidecar the module docstring describes."""
    telemetry, series = None, None
    if settings.wake_xvf_telemetry:
        from app.voice.xvf_telemetry import candidate_window

        window = candidate_window(_CLIP_SECONDS)
        if window:
            telemetry, series = window
    xvf = f" xvf={json.dumps(telemetry, separators=(',', ':'))}" if telemetry else ""
    cid = f" id={candidate.id}" if candidate.id else ""
    note(
        f"wake: candidate provider={candidate.provider} peak={candidate.peak:.3f} "
        f"threshold={candidate.threshold:.2f} fired={'YES' if candidate.fired else 'no'}"
        f"{cid}{xvf}"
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
    if candidate.id:
        label += f"-{candidate.id}"
    sidecar: dict[str, Any] = {}
    if telemetry:
        sidecar |= {"xvf": telemetry, "samples": series}
    if candidate.scores:
        sidecar["scores"] = candidate.scores
    sidecar["provenance"] = provenance(settings, candidate, telemetry)
    try:
        with sidecar_lock:
            path = write_clip(Path(settings.wake_candidate_capture_dir), label, pcm, 0)
            if candidate.id and candidate.id in _verdicts:
                _apply_gate(sidecar, _verdicts[candidate.id])
            write_sidecar(path.with_suffix(".json"), sidecar)
        prune(path.parent, settings.wake_candidate_capture_keep)
        return path
    except OSError as exc:
        note(f"wake: candidate capture failed: {exc}")
        return None
