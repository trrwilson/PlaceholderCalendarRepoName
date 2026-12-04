"""Weak labels for captured wake clips, from what happened next.

A wake clip (``app/voice/wake_candidates.py``) and the voice turn it opened
(``app/voice/debug_capture.py``) share a kiosk-minted ``wake_candidate_id``.
When a turn's capture is written, :func:`label_from_session` updates the linked
clip's JSON sidecar with a ``label`` block::

    {"auto": "likely_true" | "likely_false" | "probable_miss" | "unknown",
     "signals": [...], "source": "auto", "human": "false_wake"}  # human: optional

The rules live in :func:`auto_label` (pure; ``tests/test_wake_labels.py``):

- ``likely_false`` — the wake turn was abandoned with no command, its user
  transcript is empty, or it was stopped ("never mind", a Stop tap that ended
  an empty turn) before or within ~2 s of the reply starting.
- ``likely_true`` — outcome ``ok``, the transcript names the wake phrase, and
  minus it has at least two words (a request, not just the keyword). No LLM.
  A request with no wake phrase in the transcript (``no-wake-phrase``; a
  garbled "<word> control" near the start still counts), or a
  clip that fired within ``MARGINAL_SCORE`` of its threshold
  (``marginal-score``), is ``unknown`` instead: an answered request is not
  proof the keyword was said, and near-threshold clips are the ones a retrain
  is most sensitive to, so a person listens first (``scripts/wake_triage.py``).
- ``probable_miss`` — a candidate that did not open a turn (below threshold, or
  fired and gate-rejected) followed within 10 s by a push-to-talk turn or a
  ``likely_true`` wake turn: the person was probably trying.
- ``unknown`` — anything else.

An existing ``unknown`` auto label may be replaced; a ``human`` label is never
touched by the auto rules. Labels only edit sidecars that already exist — they
capture nothing.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import Settings

AutoLabel = str  # "likely_true" | "likely_false" | "probable_miss" | "unknown"

STOP_AFTER_REPLY_S = 2.0
MISS_FOLLOW_UP_S = 10.0
MARGINAL_SCORE = 0.10
# Speech-to-text often garbles the keyword ("Edition control", "Motion
# control"); "control" among the first few words still counts as saying it.
_WAKE_ISH = re.compile(r"^\W*(?:[\w']+\W+){0,3}control", re.IGNORECASE)
_WAKE_PHRASE = re.compile(r"\b(?:hey\s+)?mission\s+control\b", re.IGNORECASE)

# Sidecar read-modify-writes come from several request threads (candidate,
# verdict, session capture, human label); one lock keeps them whole.
sidecar_lock = threading.Lock()


def command_words(transcript: str) -> list[str]:
    """The user's words with the wake phrase and punctuation removed."""
    return re.findall(r"[\w']+", _WAKE_PHRASE.sub(" ", transcript or ""))


def auto_label(
    *,
    opened_turn: bool,
    session: dict[str, Any] | None = None,
    follow_up_s: float | None = None,
    score: float | None = None,
    threshold: float | None = None,
) -> tuple[AutoLabel, list[str]]:
    """Weak label for one wake clip.

    ``opened_turn``: the clip fired and the gate let it through. ``session``: the
    linked turn's capture metadata (``VoiceDebugCapture`` fields), when known.
    ``follow_up_s``: seconds from this clip to the next push-to-talk or
    successful wake turn, when there was one. ``score``/``threshold``: the
    clip's peak and the threshold it fired against, when known.
    """
    if session is not None:
        user = (session.get("transcript") or {}).get("user", "")
        words = command_words(user)
        outcome = session.get("outcome")
        signals = []
        if not user.strip():
            signals.append("empty-transcript")
        if outcome == "abandoned" and not words:
            signals.append("abandoned-empty")
        stop_kind = session.get("stop_kind")
        after = session.get("stop_after_reply_s")
        if stop_kind and (after is None or after <= STOP_AFTER_REPLY_S):
            signals.append(f"stop-{stop_kind}-early")
        if signals:
            return "likely_false", signals
        if outcome == "ok" and len(words) >= 2:
            doubts = []
            if not (_WAKE_PHRASE.search(user) or _WAKE_ISH.search(user)):
                doubts.append("no-wake-phrase")
            if score is not None and threshold is not None and score < threshold + MARGINAL_SCORE:
                doubts.append("marginal-score")
            return ("unknown" if doubts else "likely_true"), ["ok-with-request", *doubts]
        return "unknown", [f"outcome:{outcome}"]
    if not opened_turn and follow_up_s is not None and follow_up_s <= MISS_FOLLOW_UP_S:
        return "probable_miss", [f"follow-up:{follow_up_s:.1f}s"]
    return "unknown", []


def find_sidecar(directory: Path, candidate_id: str) -> Path | None:
    """The wake clip sidecar whose filename ends with ``candidate_id``."""
    matches = sorted(directory.glob(f"*-{candidate_id}.json")) if candidate_id else []
    return matches[-1] if matches else None


def read_sidecar(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_sidecar(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def set_auto_label(path: Path, label: AutoLabel, signals: list[str]) -> bool:
    """Write an auto label unless a non-``unknown`` one is already there."""
    with sidecar_lock:
        data = read_sidecar(path)
        current = data.get("label") or {}
        if current.get("auto") not in (None, "unknown"):
            return False
        data["label"] = current | {"auto": label, "signals": signals, "source": "auto"}
        write_sidecar(path, data)
    return True


def clip_score(sidecar: dict[str, Any]) -> dict[str, float | None]:
    """``score``/``threshold`` keyword arguments for :func:`auto_label`."""
    scores = sidecar.get("scores") or []
    threshold = (sidecar.get("provenance") or {}).get("threshold")
    return {"score": max(scores) if scores else None, "threshold": threshold}


def opened_turn(sidecar: dict[str, Any], fired: bool) -> bool:
    return fired and (sidecar.get("gate") or {}).get("decision") != "reject"


def _utc(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def label_from_session(settings: Settings, session: dict[str, Any]) -> list[Path]:
    """Label the clip this turn's ``wake_candidate_id`` names and, if the turn
    was a deliberate activation, earlier candidates it shows were missed.
    Returns the sidecars written."""
    directory = Path(settings.wake_candidate_capture_dir)
    if not directory.is_dir():
        return []
    written: list[Path] = []
    successful = not session.get("via_wake")
    linked = find_sidecar(directory, session.get("wake_candidate_id") or "")
    if linked is not None:
        label, signals = auto_label(
            opened_turn=True, session=session, **clip_score(read_sidecar(linked))
        )
        successful = label == "likely_true"
        if set_auto_label(linked, label, signals):
            written.append(linked)
    started = _utc(session.get("started_at"))
    if not successful or started is None:
        return written
    for path in directory.glob("*.json"):
        if path == linked:
            continue
        clip = read_sidecar(path)
        at = _utc((clip.get("provenance") or {}).get("captured_at_utc"))
        if at is None or not (started - timedelta(seconds=MISS_FOLLOW_UP_S) <= at <= started):
            continue
        fired = path.stem.split("-")[4:5] == ["fired"]
        label, signals = auto_label(
            opened_turn=opened_turn(clip, fired),
            follow_up_s=(started - at).total_seconds(),
        )
        if label != "unknown" and set_auto_label(path, label, signals):
            written.append(path)
    return written


def mark_human(settings: Settings, label: str, candidate_id: str | None = None) -> Path | None:
    """Set ``label.human`` on the clip ``candidate_id`` names, or on the most
    recent fired clip. Returns the sidecar written, if any."""
    directory = Path(settings.wake_candidate_capture_dir)
    if not directory.is_dir():
        return None
    if candidate_id:
        path = find_sidecar(directory, candidate_id)
    else:
        fired = sorted(p for p in directory.glob("*.json") if "-fired" in p.stem)
        path = fired[-1] if fired else None
    if path is None:
        return None
    with sidecar_lock:
        data = read_sidecar(path)
        data["label"] = (data.get("label") or {}) | {"human": label}
        write_sidecar(path, data)
    return path
