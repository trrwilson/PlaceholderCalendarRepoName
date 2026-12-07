"""Rank captured wake clips by training value — offline, read-only.

Reads the wake clip directory (``wake_candidate_capture_dir``, default
``wake-captures/``) and the voice-turn capture directory
(``voice_debug_capture_dir``, default ``voice-captures/``), joins each clip to
the turn it opened by ``wake_candidate_id`` (or, for clips from before ids,
by the ``backfill.session_file`` ``scripts/wake_backfill.py`` wrote), and writes
one CSV row per clip:

    python -m scripts.wake_triage [--wake-dir wake-captures]
        [--session-dir voice-captures] [--out wake-triage.csv]

Order: high-score ``likely_false`` first, then ``probable_miss``, then clips
whose labels conflict or need a listen (auto vs human, ``likely_true`` but
gate-rejected, or an answered request flagged ``no-wake-phrase`` /
``marginal-score``),
then everything else by score. Old clips with no id, provenance or label still
load; their columns are just empty. Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

COLUMNS = [
    "wav",
    "score",
    "fired",
    "candidate_id",
    "gate_decision",
    "gate_reasons",
    "auto_label",
    "auto_signals",
    "human_label",
    "session_wav",
    "session_outcome",
    "session_user",
    "doa_deg",
    "doa_spread_deg",
    "model_sha256",
]


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clip_name(stem: str) -> tuple[float, bool, str]:
    """(score, fired, candidate id) from ``<stamp>-<score>-<fired|cand>[-<id>]``."""
    parts = stem.split("-")
    try:
        score = int(parts[3]) / 100
    except (IndexError, ValueError):
        score = 0.0
    return score, parts[4:5] == ["fired"], parts[5] if len(parts) > 5 else ""


def load_sessions(session_dir: Path) -> dict[str, tuple[Path, dict[str, Any]]]:
    """Turn captures keyed by the wake candidate id that opened them, and by
    their sidecar file name (the key a backfilled clip carries)."""
    out: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in sorted(session_dir.glob("*.json")) if session_dir.is_dir() else []:
        meta = _json(path)
        out[path.name] = (path.with_suffix(".wav"), meta)
        cid = meta.get("wake_candidate_id")
        if cid:
            out[cid] = (path.with_suffix(".wav"), meta)
    return out


def conflicts(row: dict[str, Any]) -> bool:
    auto, human = row["auto_label"], row["human_label"]
    if human in ("false_wake", "cat") and auto == "likely_true":
        return True
    if human:
        return False
    if {"no-wake-phrase", "marginal-score"} & set(row["auto_signals"].split(";")):
        return True
    return auto == "likely_true" and row["gate_decision"] == "reject"


def priority(row: dict[str, Any]) -> tuple[int, float]:
    if row["auto_label"] == "likely_false" or row["human_label"] in ("false_wake", "cat"):
        rank = 0
    elif row["auto_label"] == "probable_miss":
        rank = 1
    elif conflicts(row):
        rank = 2
    else:
        rank = 3
    return rank, -row["score"]


def triage(wake_dir: Path, session_dir: Path) -> list[dict[str, Any]]:
    sessions = load_sessions(session_dir)
    rows = []
    for wav in sorted(wake_dir.glob("*.wav")):
        score, fired, cid = _clip_name(wav.stem)
        side = _json(wav.with_suffix(".json"))
        gate = side.get("gate") or {}
        label = side.get("label") or {}
        xvf = side.get("xvf") or {}
        model = (side.get("provenance") or {}).get("model") or {}
        key = cid or (side.get("backfill") or {}).get("session_file") or ""
        session_wav, meta = sessions.get(key, (None, {})) if key else (None, {})
        rows.append(
            {
                "wav": str(wav),
                "score": score,
                "fired": fired,
                "candidate_id": cid,
                "gate_decision": gate.get("decision", ""),
                "gate_reasons": ";".join(gate.get("reasons", [])),
                "auto_label": label.get("auto", ""),
                "auto_signals": ";".join(label.get("signals", [])),
                "human_label": label.get("human", ""),
                "session_wav": str(session_wav or ""),
                "session_outcome": meta.get("outcome") or "",
                "session_user": (meta.get("transcript") or {}).get("user", ""),
                "doa_deg": xvf.get("speaker_doa_deg", ""),
                "doa_spread_deg": xvf.get("speaker_doa_spread_deg", ""),
                "model_sha256": model.get("sha256") or "",
            }
        )
    rows.sort(key=priority)
    return rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wake-dir", type=Path, default=Path("wake-captures"))
    parser.add_argument("--session-dir", type=Path, default=Path("voice-captures"))
    parser.add_argument("--out", type=Path, default=Path("wake-triage.csv"))
    args = parser.parse_args(argv)
    rows = triage(args.wake_dir, args.session_dir)
    with args.out.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} clips -> {args.out}")


if __name__ == "__main__":
    main()
