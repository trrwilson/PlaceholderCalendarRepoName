"""Disk budgets for the voice data stores, evicting least valuable first.

Each store (wake clips, ``wake_candidate_capture_dir``; voice turns,
``voice_debug_capture_dir``) has a byte cap. Its size is scanned once and then
kept as a running total, so a write costs nothing extra; only when a write takes
a store past its cap is it ranked (every sidecar read) and evicted down to 95%
of the cap, which makes the expensive pass rare. Age comes from the filename
stamp, not mtime — labelling rewrites a sidecar.

Wake clips, first evicted first:

0. unlabelled ``cand`` clips, lowest score relative to the threshold in the
   clip's own provenance (so scores from an older model compare fairly), then
   oldest;
1. unlabelled ``fired`` clips, oldest first;
2. auto-labelled clips, oldest first.

Never evicted: clips with a human label. Evicting a clip also deletes the voice
turn it opened — one is of little use without the other.

Voice turns, first evicted first:

0. routine turns: outcome ``ok``, no failure, no early stop, and no wake clip
   still kept for them;
1. turns whose wake clip is kept but unlabelled, or that failed / were stopped;
2. turns whose wake clip is auto-labelled.

Never evicted: turns whose wake clip has a human label.

When the protected data alone exceeds a cap the store stays over it and
:func:`status` reports it ``full`` — a person decides what to drop then.
Only files directly in each directory count; subfolders are hand-kept sets.
"""

from __future__ import annotations

import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import Settings
from app.voice.trace import note
from app.voice.wake_candidates import clip_info
from app.voice.wake_labels import read_sidecar

_GB = 1024**3
_EVICT_TO = 0.95
_lock = threading.RLock()


@dataclass
class _Usage:
    used: int
    oldest: str | None  # the oldest .wav's name (its stamp)
    full: bool = False  # the last eviction could not get under the cap


_usage: dict[Path, _Usage] = {}


def _key(directory: Path) -> Path:
    return directory.resolve()


def _scan(directory: Path) -> _Usage:
    used, oldest = 0, None
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                used += entry.stat().st_size
                if entry.name.endswith(".wav") and (oldest is None or entry.name < oldest):
                    oldest = entry.name
    except OSError:
        pass
    return _Usage(used, oldest)


def usage(directory: Path) -> _Usage:
    with _lock:
        key = _key(directory)
        if key not in _usage:
            _usage[key] = _scan(directory)
        return _usage[key]


def reset() -> None:
    """Forget every running total (tests / after files change behind our back)."""
    with _lock:
        _usage.clear()


def record_write(directory: Path, *paths: Path) -> None:
    """Add freshly written files to the store's running total."""
    with _lock:
        current = usage(directory)
        for path in paths:
            try:
                current.used += path.stat().st_size
            except OSError:
                continue
            if path.suffix == ".wav" and (current.oldest is None or path.name < current.oldest):
                current.oldest = path.name


def disk_has_room(settings: Settings, directory: Path) -> bool:
    """False when the disk holding ``directory`` is below ``capture_min_free_gb``."""
    floor = settings.capture_min_free_gb * _GB
    if floor <= 0:
        return True
    probe = directory
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free >= floor
    except OSError:
        return True


def _pairs(directory: Path) -> list[tuple[Path, int]]:
    """Each clip's .wav with the bytes it and its sidecar take."""
    out = []
    for wav in directory.glob("*.wav"):
        size = 0
        for path in (wav, wav.with_suffix(".json")):
            try:
                size += path.stat().st_size
            except OSError:
                pass
        out.append((wav, size))
    return out


def _delete(wav: Path) -> None:
    wav.unlink(missing_ok=True)
    wav.with_suffix(".json").unlink(missing_ok=True)


def _evict(directory: Path, cap: int, ranked: list[tuple[tuple, Path, int]], on_evict=None) -> None:
    """Delete ``ranked`` (rank, wav, bytes) lowest rank first until under 95% of
    ``cap``; ``rank`` None marks a protected clip. Rescans afterwards."""
    current = usage(directory)
    target = int(cap * _EVICT_TO)
    used, evicted = current.used, 0
    for _rank, wav, size in sorted((r for r in ranked if r[0] is not None), key=lambda r: r[0]):
        if used <= target:
            break
        _delete(wav)
        if on_evict:
            on_evict(wav)
        used -= size
        evicted += 1
    fresh = _scan(directory)
    fresh.full = fresh.used > cap
    _usage[_key(directory)] = fresh
    note(
        f"retention: {directory.name} evicted={evicted} used={fresh.used / _GB:.2f}GB "
        f"cap={cap / _GB:.2f}GB{' FULL of protected data' if fresh.full else ''}"
    )


def _wake_rank(wav: Path, sidecar: dict[str, Any]) -> tuple | None:
    label = sidecar.get("label") or {}
    if label.get("human"):
        return None
    stamp = wav.name
    if label:
        return (2, stamp)
    score, fired = clip_info(wav)
    if fired:
        return (1, stamp)
    threshold = (sidecar.get("provenance") or {}).get("threshold") or 0.5
    return (0, score / threshold, stamp)


def _candidate_id(wav: Path) -> str | None:
    parts = wav.stem.split("-")
    return parts[5] if len(parts) > 5 else None


def _turns_by_candidate(settings: Settings) -> dict[str, list[Path]]:
    directory = Path(settings.voice_debug_capture_dir)
    out: dict[str, list[Path]] = {}
    for sidecar in directory.glob("*.json") if directory.is_dir() else []:
        cid = read_sidecar(sidecar).get("wake_candidate_id")
        if cid:
            out.setdefault(cid, []).append(sidecar.with_suffix(".wav"))
    return out


def enforce_wake(settings: Settings) -> None:
    """Evict wake clips (and the turns they opened) past the wake store's cap."""
    directory = Path(settings.wake_candidate_capture_dir)
    cap = int(settings.wake_candidate_capture_max_gb * _GB)
    with _lock:
        if cap <= 0 or usage(directory).used <= cap:
            return
        ranked = [
            (_wake_rank(wav, read_sidecar(wav.with_suffix(".json"))), wav, size)
            for wav, size in _pairs(directory)
        ]
        turns = _turns_by_candidate(settings)
        touched = False

        def drop_turns(wav: Path) -> None:
            nonlocal touched
            for turn in turns.get(_candidate_id(wav) or "", []):
                _delete(turn)
                touched = True

        _evict(directory, cap, ranked, drop_turns)
        if touched:
            _usage.pop(_key(Path(settings.voice_debug_capture_dir)), None)


def _voice_rank(
    sidecar: dict[str, Any], clip_labels: dict[str, dict[str, Any] | None], stamp: str
) -> tuple | None:
    cid = sidecar.get("wake_candidate_id")
    if cid in clip_labels:
        label = clip_labels[cid] or {}
        if label.get("human"):
            return None
        if label:
            return (2, stamp)
        return (1, stamp)
    routine = (
        sidecar.get("outcome") == "ok"
        and not sidecar.get("failure_kind")
        and not sidecar.get("stop_kind")
    )
    return (0 if routine else 1, stamp)


def enforce_voice(settings: Settings) -> None:
    """Evict voice turns past the voice store's cap."""
    directory = Path(settings.voice_debug_capture_dir)
    cap = int(settings.voice_debug_capture_max_gb * _GB)
    with _lock:
        if cap <= 0 or usage(directory).used <= cap:
            return
        wake_dir = Path(settings.wake_candidate_capture_dir)
        clip_labels: dict[str, dict[str, Any] | None] = {}
        for sidecar in wake_dir.glob("*.json") if wake_dir.is_dir() else []:
            cid = _candidate_id(sidecar)
            if cid:
                clip_labels[cid] = read_sidecar(sidecar).get("label")
        ranked = [
            (_voice_rank(read_sidecar(wav.with_suffix(".json")), clip_labels, wav.name), wav, size)
            for wav, size in _pairs(directory)
        ]
        _evict(directory, cap, ranked)


def status(settings: Settings, directory: Path, max_gb: float) -> dict[str, Any]:
    """One store's line for the Debug tab."""
    current = usage(directory)
    oldest = None
    if current.oldest:
        stamp = current.oldest[:8]
        oldest = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" if stamp.isdigit() else None
    return {
        "used_bytes": current.used,
        "max_bytes": int(max_gb * _GB),
        "oldest": oldest,
        "full": current.full,
        "disk_low": not disk_has_room(settings, directory),
    }
