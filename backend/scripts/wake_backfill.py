"""Backfill linkage, gate verdicts, provenance and labels onto old wake clips.

Clips captured before candidate ids existed (``<stamp>-<score>-<fired|cand>.wav``,
no id suffix) have no session link, gate verdict, provenance or label. This
recovers what it can from timing and the voice trace, offline:

    python -m scripts.wake_backfill [--wake-dir wake-captures]
        [--session-dir voice-captures] [--trace voice-trace.log]
        [--out wake-backfill.json] [--apply]

- **Link**: each ``fired`` clip (local time in its name) to the earliest unused
  ``via_wake`` session whose ``started_at`` (UTC) is 0–8 s later. Written as
  ``backfill: {session_file, method: "timestamp", delta_s}``.
- **Gate**: each ``wake: verdict`` trace line to the nearest fired clip within
  2 s whose score agrees (``"source": "trace"``).
- **Provenance**: provider + threshold from the matching ``wake: candidate``
  line; capture time from the name; the current model hash only when the model
  file predates the clip (else ``sha256: null``). Candidate threshold and gate
  config are not in the trace, so they are left out. ``"source": "backfill"``.
- **Labels**: ``auto_label()`` from the linked session, then the probable-miss
  rule on clip times. Existing non-``unknown`` auto labels and any clip with a
  ``human`` label are left alone.

Dry run by default: writes a JSON report and changes nothing. ``--apply`` edits
sidecars only (never WAVs, never deletes); a second ``--apply`` is a no-op.
Per-frame score curves cannot be recovered. Standard library plus
``app.voice.wake_labels.auto_label``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from app.voice.wake_labels import MISS_FOLLOW_UP_S, auto_label

LINK_WINDOW_S = (0.0, 8.0)
TRACE_MATCH_S = 2.0
_CLIP_NAME = re.compile(r"^(\d{8}-\d{6}-\d{3})-(\d{3})-(fired|cand)$")
_TRACE_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) wake: (verdict|candidate) (.*)$")
_FIELD = re.compile(r"(\w+)=(\S*)")


@dataclass
class Clip:
    wav: Path
    at: datetime  # naive local, from the name
    at_utc: datetime
    score: float
    fired: bool
    side: dict[str, Any]
    new: dict[str, Any] = field(default_factory=dict)


@dataclass
class Session:
    path: Path
    meta: dict[str, Any]
    started: datetime  # aware UTC


@dataclass
class TraceLine:
    at: datetime  # naive local, the trace's own clock
    kind: str
    fields: dict[str, str]


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def to_utc(local: datetime, tz: tzinfo | None = None) -> datetime:
    """A naive local time as aware UTC (``tz`` defaults to this machine's zone)."""
    aware = local.replace(tzinfo=tz) if tz else local.astimezone()
    return aware.astimezone(UTC)


def load_clips(wake_dir: Path, tz: tzinfo | None = None) -> list[Clip]:
    """Old-style clips only (no candidate id in the name), oldest first."""
    clips = []
    for wav in sorted(wake_dir.glob("*.wav")) if wake_dir.is_dir() else []:
        m = _CLIP_NAME.match(wav.stem)
        if not m:
            continue
        at = datetime.strptime(m[1], "%Y%m%d-%H%M%S-%f")
        side = _json(wav.with_suffix(".json"))
        clips.append(
            Clip(wav, at, to_utc(at, tz), int(m[2]) / 100, m[3] == "fired", side, _copy(side))
        )
    return clips


def _copy(data: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(data))


def load_sessions(session_dir: Path) -> list[Session]:
    sessions = []
    for path in sorted(session_dir.glob("*.json")) if session_dir.is_dir() else []:
        meta = _json(path)
        try:
            started = datetime.fromisoformat(str(meta.get("started_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if started.tzinfo is None:
            continue
        sessions.append(Session(path, meta, started))
    return sorted(sessions, key=lambda s: s.started)


def trace_files(trace: Path) -> list[Path]:
    """``trace`` plus its rotated ``.1``, ``.2``… siblings that exist."""
    files = [trace] if trace.is_file() else []
    n = 1
    while (rotated := trace.with_name(f"{trace.name}.{n}")).is_file():
        files.append(rotated)
        n += 1
    return files


def parse_trace(paths: list[Path]) -> list[TraceLine]:
    """``wake: verdict`` / ``wake: candidate`` lines (``%Y-%m-%d %H:%M:%S,%f`` local)."""
    lines = []
    for path in paths:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _TRACE_LINE.match(raw)
            if not m:
                continue
            at = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S,%f")
            lines.append(TraceLine(at, m[2], dict(_FIELD.findall(m[3]))))
    return sorted(lines, key=lambda t: t.at)


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _match_trace(
    clips: list[Clip], lines: list[TraceLine], score_key: str
) -> list[tuple[Clip, TraceLine]]:
    """Pair each line with the nearest clip within ``TRACE_MATCH_S`` whose
    two-decimal score agrees; each clip and line used at most once."""
    pairs = []
    for line in lines:
        score = _float(line.fields.get(score_key))
        if score is None:
            continue
        for clip in clips:
            delta = abs((clip.at - line.at).total_seconds())
            if delta <= TRACE_MATCH_S and round(score * 100) == round(clip.score * 100):
                pairs.append((delta, id(clip), clip, line))
    used_clips: set[int] = set()
    used_lines: set[int] = set()
    out = []
    for _, cid, clip, line in sorted(pairs, key=lambda p: (p[0], p[2].at)):
        if cid in used_clips or id(line) in used_lines:
            continue
        used_clips.add(cid)
        used_lines.add(id(line))
        out.append((clip, line))
    return out


def link_sessions(clips: list[Clip], sessions: list[Session]) -> dict[int, tuple[Session, float]]:
    """Fired clip -> earliest unused ``via_wake`` session 0–8 s after it. Sessions
    that already carry a ``wake_candidate_id`` joined directly and are skipped."""
    free = [s for s in sessions if s.meta.get("via_wake") and not s.meta.get("wake_candidate_id")]
    used: set[Path] = set()
    links: dict[int, tuple[Session, float]] = {}
    for clip in sorted((c for c in clips if c.fired), key=lambda c: c.at_utc):
        for session in free:
            delta = (session.started - clip.at_utc).total_seconds()
            if session.path not in used and LINK_WINDOW_S[0] <= delta <= LINK_WINDOW_S[1]:
                used.add(session.path)
                links[id(clip)] = (session, round(delta, 3))
                break
    return links


def model_file_identity(model_file: Path | None, at: datetime) -> dict[str, Any] | None:
    """``{file, sha256}`` like ``model_identity``; the hash only when the file
    was last modified before ``at`` (naive local)."""
    if model_file is None:
        return None
    sha = None
    try:
        if datetime.fromtimestamp(model_file.stat().st_mtime) < at:
            sha = hashlib.sha256(model_file.read_bytes()).hexdigest()[:12]
    except OSError:
        pass
    return {"file": model_file.name, "sha256": sha}


def _set_label(clip: Clip, label: str, signals: list[str]) -> bool:
    current = clip.new.get("label") or {}
    if current.get("human") or current.get("auto") not in (None, "unknown"):
        return False
    clip.new["label"] = current | {"auto": label, "signals": signals, "source": "backfill"}
    return True


def backfill(
    wake_dir: Path,
    session_dir: Path,
    traces: list[Path],
    model_file: Path | None = None,
    tz: tzinfo | None = None,
) -> tuple[list[Clip], dict[str, Any]]:
    """Compute the new sidecar for every old clip (``Clip.new``) and the counts."""
    clips = load_clips(wake_dir, tz)
    sessions = load_sessions(session_dir)
    lines = parse_trace(traces)
    fired = [c for c in clips if c.fired]

    links = link_sessions(clips, sessions)
    for clip in fired:
        if id(clip) in links:
            session, delta = links[id(clip)]
            clip.new["backfill"] = {
                "session_file": session.path.name,
                "method": "timestamp",
                "delta_s": delta,
            }

    verdicts = [t for t in lines if t.kind == "verdict"]
    recovered = 0
    for clip, line in _match_trace(fired, verdicts, "score"):
        if "gate" in clip.side and (clip.side["gate"] or {}).get("source") != "trace":
            continue
        reasons = line.fields.get("reasons", "")
        clip.new["gate"] = {
            "decision": line.fields.get("decision"),
            "reasons": [r for r in reasons.split(",") if r],
            "speaking": line.fields.get("speaking") == "yes",
            "source": "trace",
        }
        recovered += 1

    candidates = {
        id(c): t
        for c, t in _match_trace(clips, [t for t in lines if t.kind == "candidate"], "peak")
    }
    for clip in clips:
        prov = clip.new.get("provenance")
        if prov and prov.get("source") != "backfill":
            continue
        prov = {"source": "backfill"}
        model = model_file_identity(model_file, clip.at)
        if model:
            prov["model"] = model
        line = candidates.get(id(clip))
        if line:
            prov["provider"] = line.fields.get("provider")
            prov["threshold"] = _float(line.fields.get("threshold"))
        prov["captured_at"] = clip.at.isoformat(timespec="milliseconds")
        prov["captured_at_utc"] = clip.at_utc.isoformat(timespec="milliseconds")
        clip.new["provenance"] = prov

    # Labels: linked turns first, then gate rejects, then the probable-miss rule.
    opened: dict[int, bool] = {}
    for clip in clips:
        opened[id(clip)] = clip.fired and (clip.new.get("gate") or {}).get("decision") != "reject"
        if id(clip) in links:
            _set_label(clip, *auto_label(opened_turn=True, session=links[id(clip)][0].meta))
        elif clip.fired and not opened[id(clip)]:
            _set_label(clip, "unknown", ["gate-reject"])
    follow_ups = [
        s.started
        for s in sessions
        if not s.meta.get("via_wake")
        or auto_label(opened_turn=True, session=s.meta)[0] == "likely_true"
    ]
    for clip in clips:
        if opened[id(clip)]:
            continue
        gaps = [
            (t - clip.at_utc).total_seconds()
            for t in follow_ups
            if 0 < (t - clip.at_utc).total_seconds() <= MISS_FOLLOW_UP_S
        ]
        if gaps:
            label, signals = auto_label(opened_turn=False, follow_up_s=min(gaps))
            if label != "unknown":
                _set_label(clip, label, signals)

    labels: dict[str, int] = {}
    for clip in clips:
        value = (clip.new.get("label") or {}).get("auto") or "none"
        labels[value] = labels.get(value, 0) + 1
    summary = {
        "clips": len(clips),
        "fired": len(fired),
        "linked": len(links),
        "unlinked_fired": len(fired) - len(links),
        "verdicts_recovered": recovered,
        "provenance_from_trace": len(candidates),
        "labels": dict(sorted(labels.items())),
        "sidecars_changed": sum(c.new != c.side for c in clips),
        "note": "per-frame score curves cannot be recovered for these clips",
    }
    return clips, summary


def apply(clips: list[Clip]) -> int:
    """Write changed sidecars; returns how many."""
    written = 0
    for clip in clips:
        if clip.new != clip.side:
            clip.wav.with_suffix(".json").write_text(
                json.dumps(clip.new, indent=1), encoding="utf-8"
            )
            written += 1
    return written


def _default_model_file() -> Path | None:
    from app.config import Settings
    from app.voice.wake_candidates import _FRONTEND_PUBLIC

    configured = Settings().wake_word_model_path
    for candidate in (Path(configured), _FRONTEND_PUBLIC / configured.lstrip("/")):
        if candidate.is_file():
            return candidate
    return None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wake-dir", type=Path, default=Path("wake-captures"))
    parser.add_argument("--session-dir", type=Path, default=Path("voice-captures"))
    parser.add_argument("--trace", type=Path, default=Path("voice-trace.log"))
    parser.add_argument("--out", type=Path, default=Path("wake-backfill.json"))
    parser.add_argument("--apply", action="store_true", help="edit sidecars (default: dry run)")
    args = parser.parse_args(argv)
    clips, summary = backfill(
        args.wake_dir, args.session_dir, trace_files(args.trace), _default_model_file()
    )
    changes = [
        {"wav": c.wav.name, "before": c.side, "after": c.new} for c in clips if c.new != c.side
    ]
    args.out.write_text(json.dumps({"summary": summary, "changes": changes}, indent=1), "utf-8")
    if args.apply:
        summary["written"] = apply(clips)
    print(json.dumps(summary, indent=1))
    print(f"report -> {args.out}" + ("" if args.apply else " (dry run; nothing written)"))


if __name__ == "__main__":
    main()
