"""Backfill of pre-candidate-id wake clips (``scripts/wake_backfill.py``).
Synthetic empty WAVs and hand-written sidecars/trace lines only — no real audio."""

import json
from datetime import timedelta, timezone
from pathlib import Path

import pytest

import scripts.wake_backfill as wake_backfill
from scripts.wake_backfill import backfill, main, parse_trace, to_utc, trace_files
from scripts.wake_triage import triage

PST = timezone(timedelta(hours=-8))


@pytest.fixture(autouse=True)
def _pst(monkeypatch: pytest.MonkeyPatch) -> None:
    """``main()`` uses the machine's zone; pin it so the tests don't depend on the host."""
    monkeypatch.setattr(wake_backfill, "to_utc", lambda local, tz=None: to_utc(local, tz or PST))


def _clip(wake: Path, stamp: str, score: int, kind: str, side: dict | None = None) -> Path:
    wav = wake / f"{stamp}-{score:03d}-{kind}.wav"
    wav.write_bytes(b"")
    if side is not None:
        wav.with_suffix(".json").write_text(json.dumps(side), encoding="utf-8")
    return wav


def _session(sessions: Path, name: str, started_utc: str, **meta: object) -> Path:
    path = sessions / f"{name}.json"
    body = {"started_at": started_utc, "via_wake": True, "outcome": "ok"} | meta
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    wake, sessions = tmp_path / "wake", tmp_path / "sessions"
    wake.mkdir()
    sessions.mkdir()
    return wake, sessions


def _ok(user: str = "Mission Control what's on today") -> dict:
    return {"transcript": {"user": user, "assistant": "Here."}}


def test_local_clip_times_match_utc_sessions(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    _clip(wake, "20261202-140000-000", 90, "fired")  # 14:00 PST = 22:00 UTC
    _session(sessions, "a", "2026-12-02T22:00:03.000Z", **_ok())
    _session(sessions, "decoy", "2026-12-02T14:00:03.000Z", **_ok())  # naive-as-UTC trap

    clips, summary = backfill(wake, sessions, [], tz=PST)

    assert summary["linked"] == 1
    assert clips[0].new["backfill"] == {
        "session_file": "a.json",
        "method": "timestamp",
        "delta_s": 3.0,
    }
    assert clips[0].new["label"]["auto"] == "likely_true"
    assert clips[0].new["label"]["source"] == "backfill"
    assert to_utc(clips[0].at, PST).hour == 22


def test_each_session_links_at_most_one_clip(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    _clip(wake, "20261202-140000-000", 90, "fired")
    _clip(wake, "20261202-140002-000", 88, "fired")
    _session(sessions, "only", "2026-12-02T22:00:04.000Z", **_ok())
    _session(sessions, "late", "2026-12-02T22:00:20.000Z", **_ok())  # past 8 s for both
    _session(sessions, "ptt", "2026-12-02T22:00:05.000Z", via_wake=False)
    _session(sessions, "new", "2026-12-02T22:00:06.000Z", wake_candidate_id="abc123abc123")

    clips, summary = backfill(wake, sessions, [], tz=PST)

    assert summary["linked"] == 1 and summary["unlinked_fired"] == 1
    assert clips[0].new["backfill"]["session_file"] == "only.json"
    assert "backfill" not in clips[1].new


def test_trace_parsing_recovers_gate_and_provenance(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    _clip(wake, "20261202-180459-500", 88, "fired")
    _clip(wake, "20261202-180459-900", 88, "cand")  # not fired: no verdict
    trace = tmp_path / "voice-trace.log"
    trace.write_text(
        "2026-12-02 18:04:59,047 wake: verdict decision=reject reasons=agc:18.5,kiosk-speaking "
        'provider=openwakeword score=0.882 speaking=yes xvf={"n":26}\n'
        "2026-12-02 18:04:59,600 something else\n",
        encoding="utf-8",
    )
    trace.with_name("voice-trace.log.1").write_text(
        "2026-12-02 18:04:59,450 wake: candidate provider=openwakeword peak=0.882 "
        "threshold=0.80 fired=YES\n"
        "2026-12-02 18:04:59,880 wake: candidate provider=openwakeword peak=0.881 "
        "threshold=0.80 fired=no\n"
        "2026-12-02 18:04:59,950 wake: verdict decision=accept reasons= provider=x "
        "score=0.500 speaking=no\n",  # score disagrees: unmatched
        encoding="utf-8",
    )
    files = trace_files(trace)
    assert [p.name for p in files] == ["voice-trace.log", "voice-trace.log.1"]
    assert len(parse_trace(files)) == 4

    clips, summary = backfill(wake, sessions, files, tz=PST)

    fired, cand = clips
    assert summary["verdicts_recovered"] == 1
    assert fired.new["gate"] == {
        "decision": "reject",
        "reasons": ["agc:18.5", "kiosk-speaking"],
        "speaking": True,
        "source": "trace",
    }
    assert fired.new["label"]["signals"] == ["gate-reject"]
    assert "gate" not in cand.new
    assert fired.new["provenance"]["threshold"] == 0.8
    assert fired.new["provenance"]["provider"] == "openwakeword"
    assert cand.new["provenance"]["source"] == "backfill"
    assert cand.new["provenance"]["captured_at_utc"].startswith("2026-12-03T02:04:59.900")


def test_model_hash_only_when_model_predates_clip(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    _clip(wake, "20000101-000000-000", 50, "cand")
    _clip(wake, "29990101-000000-000", 50, "cand")
    model = tmp_path / "mission_control.onnx"
    model.write_bytes(b"model")

    old, new = backfill(wake, sessions, [], model_file=model, tz=PST)[0]

    assert old.new["provenance"]["model"] == {"file": "mission_control.onnx", "sha256": None}
    assert new.new["provenance"]["model"]["sha256"] is not None


def test_probable_miss_and_existing_labels_left_alone(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    miss = _clip(wake, "20261202-140000-000", 60, "cand")
    human = _clip(wake, "20261202-140001-000", 61, "cand", {"label": {"human": "false_wake"}})
    kept = _clip(
        wake,
        "20261202-140002-000",
        62,
        "cand",
        {"label": {"auto": "likely_false", "source": "auto"}},
    )
    _session(sessions, "ptt", "2026-12-02T22:00:06.000Z", via_wake=False)

    def labels() -> dict[str, dict]:
        return {
            p.name: json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))["label"]
            for p in (human, kept)
        }

    before = labels()

    clips, summary = backfill(wake, sessions, [], tz=PST)

    assert clips[0].new["label"] == {
        "auto": "probable_miss",
        "signals": ["follow-up:6.0s"],
        "source": "backfill",
    }
    assert clips[1].new["label"] == {"human": "false_wake"}
    assert clips[2].new["label"] == {"auto": "likely_false", "source": "auto"}
    assert summary["labels"]["probable_miss"] == 1
    main(
        [
            "--wake-dir",
            str(wake),
            "--session-dir",
            str(sessions),
            "--trace",
            str(tmp_path / "none.log"),
            "--out",
            str(tmp_path / "r.json"),
            "--apply",
        ]
    )
    assert labels() == before
    assert json.loads(miss.with_suffix(".json").read_text(encoding="utf-8"))["label"]["auto"] == (
        "probable_miss"
    )


def test_dry_run_writes_nothing_and_apply_is_idempotent(tmp_path: Path) -> None:
    wake, sessions = _dirs(tmp_path)
    wav = _clip(wake, "20261202-140000-000", 90, "fired", {"xvf": {"n": 1}})
    _clip(wake, "20261202-150000-000", 40, "cand")
    _session(sessions, "a", "2026-12-02T22:00:03.000Z", **_ok())
    out = tmp_path / "report.json"
    args = [
        "--wake-dir",
        str(wake),
        "--session-dir",
        str(sessions),
        "--trace",
        str(tmp_path / "none.log"),
        "--out",
        str(out),
    ]

    def snapshot() -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(wake.iterdir())}

    original = snapshot()
    main(args)
    assert snapshot() == original
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["summary"]["sidecars_changed"] == 2

    main([*args, "--apply"])
    applied = snapshot()
    assert applied[wav.name] == original[wav.name]  # WAV untouched
    assert json.loads(applied[wav.with_suffix(".json").name])["xvf"] == {"n": 1}

    main([*args, "--apply"])
    assert snapshot() == applied
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["sidecars_changed"] == 0

    rows = {Path(r["wav"]).name: r for r in triage(wake, sessions)}
    assert rows[wav.name]["session_wav"].endswith("a.wav")
    assert rows[wav.name]["auto_label"] == "likely_true"
