"""Enrol and evaluate the prototype speaker ID against labelled captures.

Run from ``backend/`` with ``python -m scripts.speaker_eval <command>``. Needs
onnxruntime and the per-install ECAPA model (``--model``, default the
``speaker_id_model_path`` setting). Not CI — real audio, real model.

Labels are a CSV of ``file,person`` (``person`` may be ``other`` for TV,
the kiosk's own voice, guests…); ``file`` is relative to the CSV or absolute.
``label`` writes rows for every capture in a time window so a scripted session
("Sarah, ten requests from the couch, 19:00–19:10") labels itself:

    python -m scripts.speaker_eval label labels.csv sarah 20261204-190000 20261204-191000
    python -m scripts.speaker_eval eval labels.csv          # leave-one-out report
    python -m scripts.speaker_eval enroll labels.csv        # write the profiles file
    python -m scripts.speaker_eval guess voice-captures/*.wav
"""

from __future__ import annotations

import argparse
import csv
import glob
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from app.config import get_settings
from app.voice.speaker_id import (
    UNKNOWN,
    OnnxEmbedder,
    Profiles,
    Thresholds,
    identify,
    identify_audio,
    read_wav,
    thresholds_from,
    voiced,
)


def _rows(labels: Path) -> list[tuple[Path, str]]:
    out = []
    with labels.open(newline="", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) < 2 or row[0].startswith("#") or row[0] == "file":
                continue
            p = Path(row[0])
            out.append((p if p.is_absolute() else labels.parent / p, row[1].strip().lower()))
    return out


def cmd_label(a) -> None:
    files = sorted(Path(a.dir).glob("*.wav"))
    picked = [f for f in files if a.start <= f.name[: len(a.start)] <= a.end]
    new = not Path(a.labels).exists()
    with open(a.labels, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["file", "person"])
        for p in picked:
            w.writerow([str(p.resolve()), a.person])
    print(f"labelled {len(picked)} captures as {a.person}")


def _embed_labelled(a, th: Thresholds):
    """Embeddings of labelled files that pass the quality gate, plus gate rejects."""
    embed = OnnxEmbedder(a.model)
    items, rejects = [], Counter()
    for path, person in _rows(Path(a.labels)):
        speech = voiced(read_wav(path.read_bytes()))
        rms = float(np.sqrt((speech**2).mean())) if len(speech) else 0.0
        if len(speech) / 16000 < th.min_voiced_s or rms < th.min_rms:
            rejects[person] += 1
            continue
        items.append((path, person, embed(speech)))
    return items, rejects


def cmd_eval(a) -> None:
    th = thresholds_from(get_settings())
    items, rejects = _embed_labelled(a, th)
    people = sorted({p for _, p, _ in items if p != "other"})
    print(f"gated out (too short/quiet): {dict(rejects)}")
    for score in (th.min_score - 0.1, th.min_score, th.min_score + 0.1):
        t = Thresholds(score, th.min_margin, th.min_voiced_s, th.min_rms)
        confusion: dict[str, Counter] = defaultdict(Counter)
        for i, (_, truth, e) in enumerate(items):
            rest = {
                p: [x for j, (_, q, x) in enumerate(items) if q == p and j != i] for p in people
            }
            confusion[truth][identify(e, Profiles.from_embeddings(rest), t).label] += 1
        print(f"\nmin_score={score:.2f} min_margin={t.min_margin:.2f}  (rows=truth, cols=guess)")
        cols = [*people, UNKNOWN]
        print(f"{'':>8} " + " ".join(f"{c:>8}" for c in cols))
        for truth in [*people, "other"]:
            if confusion[truth]:
                print(f"{truth:>8} " + " ".join(f"{confusion[truth][c]:>8}" for c in cols))


def cmd_enroll(a) -> None:
    th = thresholds_from(get_settings())
    items, rejects = _embed_labelled(a, th)
    by_person: dict[str, list[np.ndarray]] = defaultdict(list)
    for _, person, e in items:
        if person != "other":
            by_person[person].append(e)
    Profiles.from_embeddings(by_person).save(a.out)
    counts = {k: len(v) for k, v in by_person.items()}
    print(f"wrote {a.out}: {counts}; gated out {dict(rejects)}")


def cmd_guess(a) -> None:
    settings = get_settings()
    embed, profiles = OnnxEmbedder(a.model), Profiles.load(a.profiles)
    for pattern in a.files:
        for f in sorted(glob.glob(pattern)):
            guess = identify_audio(
                read_wav(Path(f).read_bytes()), embed, profiles, thresholds_from(settings)
            )
            print(f"{Path(f).name}: {guess.summary()}")


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", default=s.speaker_id_model_path)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("label")
    for name in ("labels", "person", "start", "end"):
        p.add_argument(name)
    p.add_argument("--dir", default=s.voice_debug_capture_dir)
    p.set_defaults(fn=cmd_label)
    p = sub.add_parser("eval")
    p.add_argument("labels")
    p.set_defaults(fn=cmd_eval)
    p = sub.add_parser("enroll")
    p.add_argument("labels")
    p.add_argument("--out", default=s.speaker_id_profiles_path)
    p.set_defaults(fn=cmd_enroll)
    p = sub.add_parser("guess")
    p.add_argument("files", nargs="+")
    p.add_argument("--profiles", default=s.speaker_id_profiles_path)
    p.set_defaults(fn=cmd_guess)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
