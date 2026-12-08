"""Human review of captured wake clips, for the kiosk's Debug tab.

Reads the wake clip directory (``wake_candidate_capture_dir``) and joins each
fired clip to the voice turn it opened (``voice_debug_capture_dir``) — by
``wake_candidate_id``, or by the ``backfill.session_file`` an old clip carries.
Serves the latest activations plus one filtered list (:data:`FILTERS`; the
review queue, :func:`needs_review`, by default), and
writes ``label.human`` (``true_wake`` / ``false_wake`` / ``cat``, a just-for-fun
reject, or clears it to undo).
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
HUMAN_LABELS = ("true_wake", "false_wake", "cat")  # cat: for fun; trains as false_wake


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


def _unjudged(fired: bool, auto: set[str | None] | None = None):
    def match(is_fired: bool, label: dict[str, Any], _gate: dict[str, Any]) -> bool:
        if label.get("human") or is_fired != fired:
            return False
        return auto is None or label.get("auto") in auto

    return match


# Debug tab list filters: name -> predicate(fired, label, gate). All but
# "labelled" and "cat" select clips with no human judgment yet.
FILTERS = {
    "queue": lambda fired, label, gate: fired and needs_review(label, gate),
    "unlabelled": _unjudged(True),
    "likely_true": _unjudged(True, {"likely_true"}),
    "likely_false": _unjudged(True, {"likely_false"}),
    "unsure": _unjudged(True, {"unknown", "probable_miss", None}),
    "not_fired": _unjudged(False),
    "labelled": lambda _fired, label, _gate: bool(label.get("human")),
    "cat": lambda _fired, label, _gate: label.get("human") == "cat",
}


class _Sessions:
    """Voice turn captures, listed once and read on demand, so one listing
    serves every clip in a snapshot."""

    def __init__(self, settings: Settings) -> None:
        self.directory = Path(settings.voice_debug_capture_dir)
        names = sorted(self.directory.glob("*.json")) if self.directory.is_dir() else []
        self.started = [(at, path) for path in names if (at := _stamp(path.stem))]
        self._ids: dict[Path, Any] = {}

    def find(self, stem: str, sidecar: dict[str, Any]) -> Path | None:
        """The voice turn capture this clip opened, if one was kept."""
        backfilled = (sidecar.get("backfill") or {}).get("session_file")
        if backfilled:
            path = self.directory / Path(backfilled).name
            return path if path.is_file() else None
        parts = stem.split("-")
        at = _stamp(stem)
        if len(parts) < 6 or at is None:
            return None
        until = at + timedelta(seconds=SESSION_WINDOW_S)
        for started, path in self.started:
            if not at <= started <= until:
                continue
            if path not in self._ids:
                self._ids[path] = read_sidecar(path).get("wake_candidate_id")
            if self._ids[path] == parts[5]:
                return path
        return None


def clip_item(
    settings: Settings,
    path: Path,
    *,
    detail: bool = False,
    sessions: _Sessions | None = None,
) -> dict[str, Any]:
    """One clip for the Debug tab; ``detail`` adds the full sidecar and turn
    metadata for the info sheet."""
    stem = path.stem
    sidecar = read_sidecar(path)
    session_path = (sessions or _Sessions(settings)).find(stem, sidecar)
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


def review_snapshot(
    settings: Settings, filter: str = "queue", recent: int = 3, limit: int = 500
) -> dict[str, Any]:
    """The latest ``recent`` activations, the clips ``filter`` selects (newest
    first, at most ``limit``), and every filter's count."""
    directory = Path(settings.wake_candidate_capture_dir)
    clips = sorted(directory.glob("*.json"), reverse=True) if directory.is_dir() else []
    sessions = _Sessions(settings)
    counts = dict.fromkeys(FILTERS, 0)
    chosen: list[Path] = []
    fired: list[Path] = []
    for path in clips:
        if not re.match(CLIP_STEM, path.stem):
            continue
        is_fired = "-fired" in path.stem
        if is_fired:
            fired.append(path)
        side = read_sidecar(path)
        label, gate = side.get("label") or {}, side.get("gate") or {}
        for name, match in FILTERS.items():
            if match(is_fired, label, gate):
                counts[name] += 1
                if name == filter and len(chosen) < limit:
                    chosen.append(path)
    return {
        "recent": [clip_item(settings, p, sessions=sessions) for p in fired[:recent]],
        "queue": [clip_item(settings, p, sessions=sessions) for p in chosen],
        "filter": filter,
        "counts": counts,
    }


def session_audio(settings: Settings, stem: str) -> Path | None:
    path = clip_path(settings, stem, ".json")
    if path is None:
        return None
    session = _Sessions(settings).find(stem, read_sidecar(path))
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
