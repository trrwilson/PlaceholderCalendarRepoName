"""Human review of captured wake clips, for the kiosk's Debug tab.

Reads the wake clip directory (``wake_candidate_capture_dir``) and joins each
fired clip to the voice turn it opened (``voice_debug_capture_dir``) — by
``wake_candidate_id``, or by the ``backfill.session_file`` an old clip carries.
Serves the latest activations plus the review queue (:func:`needs_review`), and
writes ``label.human`` (``true_wake`` / ``false_wake``, or clears it to undo).
Clips are addressed by file stem, so old clips with no candidate id work too.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import Settings
from app.voice.wake_labels import read_sidecar, sidecar_lock, write_sidecar

CLIP_STEM = r"^\d{8}-\d{6}-\d{3}-\d{3}-(?:fired|cand)(?:-[A-Za-z0-9]{1,40})?$"
REVIEW_SIGNALS = {"no-wake-phrase", "marginal-score"}
SESSION_WINDOW_S = 60.0
HUMAN_LABELS = ("true_wake", "false_wake")


def needs_review(label: dict[str, Any], gate: dict[str, Any]) -> bool:
    """A clip a person should hear before it trains anything: no human label
    yet, and either the auto rules doubted an answered request or they called
    it ``likely_true`` although the gate rejected it."""
    if label.get("human"):
        return False
    if REVIEW_SIGNALS & set(label.get("signals") or []):
        return True
    return label.get("auto") == "likely_true" and gate.get("decision") == "reject"


def _stamp(stem: str) -> datetime | None:
    try:
        return datetime.strptime(stem[:19], "%Y%m%d-%H%M%S-%f")
    except ValueError:
        return None


def clip_path(settings: Settings, stem: str, suffix: str) -> Path | None:
    if not re.match(CLIP_STEM, stem):
        return None
    path = Path(settings.wake_candidate_capture_dir) / f"{stem}{suffix}"
    return path if path.is_file() else None


def _session(settings: Settings, stem: str, sidecar: dict[str, Any]) -> Path | None:
    """The voice turn capture this clip opened, if one was kept."""
    directory = Path(settings.voice_debug_capture_dir)
    backfilled = (sidecar.get("backfill") or {}).get("session_file")
    if backfilled:
        path = directory / Path(backfilled).name
        return path if path.is_file() else None
    parts = stem.split("-")
    at = _stamp(stem)
    if len(parts) < 6 or at is None or not directory.is_dir():
        return None
    for path in sorted(directory.glob(f"{at:%Y%m%d}-*.json")):
        started = _stamp(path.stem)
        if started is None or not at <= started <= at + timedelta(seconds=SESSION_WINDOW_S):
            continue
        if read_sidecar(path).get("wake_candidate_id") == parts[5]:
            return path
    return None


def clip_item(settings: Settings, path: Path, *, detail: bool = False) -> dict[str, Any]:
    """One clip for the Debug tab; ``detail`` adds the full sidecar and turn
    metadata for the info sheet."""
    stem = path.stem
    sidecar = read_sidecar(path)
    session_path = _session(settings, stem, sidecar)
    session = read_sidecar(session_path) if session_path else {}
    label = sidecar.get("label") or {}
    gate = sidecar.get("gate") or {}
    at = _stamp(stem)
    try:
        score = int(stem.split("-")[3]) / 100
    except (IndexError, ValueError):
        score = None
    item: dict[str, Any] = {
        "id": stem,
        "captured_at": at.isoformat(timespec="seconds") if at else None,
        "score": score,
        "transcript": (session.get("transcript") or {}).get("user") or "",
        "reply": (session.get("transcript") or {}).get("assistant") or "",
        "auto_label": label.get("auto"),
        "signals": label.get("signals") or [],
        "human_label": label.get("human"),
        "gate_decision": gate.get("decision"),
        "needs_review": needs_review(label, gate),
        "has_session_audio": bool(session_path and session_path.with_suffix(".wav").is_file()),
    }
    if detail:
        item["sidecar"] = sidecar
        item["session"] = session | ({"file": session_path.name} if session_path else {})
    return item


def review_snapshot(settings: Settings, recent: int = 3) -> dict[str, Any]:
    """The latest ``recent`` activations and every clip awaiting review, newest
    first."""
    directory = Path(settings.wake_candidate_capture_dir)
    fired = sorted(directory.glob("*-fired*.json"), reverse=True) if directory.is_dir() else []
    queue = []
    for path in fired:
        side = read_sidecar(path)
        if needs_review(side.get("label") or {}, side.get("gate") or {}):
            queue.append(clip_item(settings, path))
    return {
        "recent": [clip_item(settings, path) for path in fired[:recent]],
        "queue": queue,
    }


def session_audio(settings: Settings, stem: str) -> Path | None:
    path = clip_path(settings, stem, ".json")
    if path is None:
        return None
    session = _session(settings, stem, read_sidecar(path))
    audio = session.with_suffix(".wav") if session else None
    return audio if audio and audio.is_file() else None


def set_human(settings: Settings, stem: str, label: str | None) -> dict[str, Any] | None:
    """Set (or, with ``None``, clear) ``label.human``; returns the updated item."""
    path = clip_path(settings, stem, ".json")
    if path is None:
        return None
    with sidecar_lock:
        data = read_sidecar(path)
        current = dict(data.get("label") or {})
        if label is None:
            current.pop("human", None)
        else:
            current["human"] = label
        data["label"] = current
        write_sidecar(path, data)
    return clip_item(settings, path)
