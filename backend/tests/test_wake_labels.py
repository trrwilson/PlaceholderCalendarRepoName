"""Wake clip labels, linkage, provenance and retention (``app/voice/wake_labels.py``,
``app/voice/wake_candidates.py``, ``POST /api/voice/wake/label``) and the offline
triage join (``scripts/wake_triage.py``). Synthetic silence only — no real audio."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.models import WakeCandidate
from app.voice.wake_labels import auto_label


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    import app.voice.wake_candidates as wake_candidates

    monkeypatch.setattr(wake_candidates, "note", lambda _line: None)
    wake_candidates._verdicts.clear()
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _settings(tmp_path: Path, **kw) -> Settings:
    return Settings(
        _env_file=None,
        wake_candidate_capture_until="2999-01-01T00:00",
        wake_candidate_capture_dir=str(tmp_path),
        **kw,
    )


def _candidate(**kw) -> WakeCandidate:
    pcm = base64.b64encode(b"\0\0" * 1600).decode()
    return WakeCandidate(
        **(
            {"provider": "openwakeword", "peak": 0.9, "threshold": 0.65, "fired": True, "pcm": pcm}
            | kw
        )
    )


def _sidecar(path: Path) -> dict:
    return json.loads(path.with_suffix(".json").read_text())


# -- the rules ----------------------------------------------------------------


def _session(user: str, outcome: str = "ok", **kw) -> dict:
    return {"transcript": {"user": user, "assistant": ""}, "outcome": outcome, **kw}


def test_auto_label_likely_true_for_an_ok_request() -> None:
    label, _ = auto_label(opened_turn=True, session=_session("Mission Control, what's on today"))
    assert label == "likely_true"


@pytest.mark.parametrize(
    ("session", "signal"),
    [
        (_session("", "abandoned"), "abandoned-empty"),
        (_session("Mission Control", "abandoned"), "abandoned-empty"),
        (_session("   "), "empty-transcript"),
        (_session("never mind", "stopped", stop_kind="voice"), "stop-voice-early"),
        (
            _session("what's on today", stop_kind="voice", stop_after_reply_s=1.5),
            "stop-voice-early",
        ),
    ],
)
def test_auto_label_likely_false(session: dict, signal: str) -> None:
    label, signals = auto_label(opened_turn=True, session=session)
    assert label == "likely_false"
    assert signal in signals


def test_auto_label_probable_miss_and_unknown() -> None:
    assert auto_label(opened_turn=False, follow_up_s=4.0)[0] == "probable_miss"
    assert auto_label(opened_turn=False, follow_up_s=12.0)[0] == "unknown"
    assert auto_label(opened_turn=False)[0] == "unknown"
    assert auto_label(opened_turn=True, follow_up_s=3.0)[0] == "unknown"
    # A one-word ok turn is not evidence either way; a stop well into the reply
    # to a real request does not make it a false wake.
    late = _session("Mission Control, what's on today", stop_kind="voice", stop_after_reply_s=6)
    assert auto_label(opened_turn=True, session=late)[0] == "likely_true"
    assert auto_label(opened_turn=True, session=_session("weather"))[0] == "unknown"


def test_an_answered_request_needs_the_wake_phrase_and_a_clear_score() -> None:
    # A real 0.70 false wake: mid-conversation speech, answered by the assistant.
    overheard = _session("it by prescription because I hate running errands in athleisure.")
    assert auto_label(opened_turn=True, session=overheard) == (
        "unknown",
        ["ok-with-request", "no-wake-phrase"],
    )
    garbled = _session("Edition control, stop the timer.")
    assert auto_label(opened_turn=True, session=garbled)[0] == "likely_true"
    ask = _session("Hey Mission Control, what's on today")
    near = {"score": 0.70, "threshold": 0.65}
    assert auto_label(opened_turn=True, session=ask, **near) == (
        "unknown",
        ["ok-with-request", "marginal-score"],
    )
    assert auto_label(opened_turn=True, session=ask, score=0.9, threshold=0.65)[0] == "likely_true"
    assert auto_label(opened_turn=True, session=overheard, **near)[1][1:] == [
        "no-wake-phrase",
        "marginal-score",
    ]


def test_session_label_reads_the_clip_score(tmp_path: Path) -> None:
    from app.voice.wake_candidates import record_candidate
    from app.voice.wake_labels import label_from_session

    settings = _settings(tmp_path)
    hit = record_candidate(settings, _candidate(id="n1", peak=0.7, scores=[0.4, 0.7]))
    session = _session("Mission Control, start a timer") | {
        "via_wake": True,
        "wake_candidate_id": "n1",
    }
    label_from_session(settings, session)
    assert _sidecar(hit)["label"]["auto"] == "unknown"
    assert "marginal-score" in _sidecar(hit)["label"]["signals"]


# -- sidecar contents ------------------------------------------------------------


def test_sidecar_carries_id_verdict_provenance_and_scores(tmp_path: Path) -> None:
    from app.voice.wake_candidates import attach_verdict, record_candidate

    settings = _settings(tmp_path, wake_gate_enabled=True)
    # The verdict may land before the clip …
    attach_verdict(settings, "abc123", "reject", ["speaker-sector:320"], True)
    path = record_candidate(settings, _candidate(id="abc123", scores=[0.4, 0.71, 0.9]))
    assert path is not None and path.name.endswith("-090-fired-abc123.wav")
    side = _sidecar(path)
    assert side["gate"] == {
        "decision": "reject",
        "reasons": ["speaker-sector:320"],
        "speaking": True,
    }
    assert side["label"] == {"auto": "unknown", "signals": ["gate-reject"], "source": "auto"}
    assert side["scores"] == [0.4, 0.71, 0.9]
    prov = side["provenance"]
    assert prov["model"]["file"] == "mission_control.onnx"
    assert prov["provider"] == "openwakeword"
    assert prov["threshold"] == 0.65
    assert prov["candidate_threshold"] == settings.wake_candidate_threshold
    assert prov["gate"].startswith("2026-12-02") and "agc_max=11" in prov["gate"]
    assert prov["captured_at_utc"].endswith("+00:00") and "T" in prov["captured_at"]

    # … or after it.
    other = record_candidate(settings, _candidate(id="def456"))
    attach_verdict(settings, "def456", "accept", ["near-speech"], False)
    assert _sidecar(other)["gate"]["decision"] == "accept"
    assert "label" not in _sidecar(other)


def test_model_identity_hashes_a_local_file(tmp_path: Path) -> None:
    from app.voice.wake_candidates import model_identity

    model = tmp_path / "m.onnx"
    model.write_bytes(b"not a model")
    assert model_identity(str(model))["sha256"] is not None
    assert model_identity(str(tmp_path / "missing.onnx")) == {
        "file": "missing.onnx",
        "sha256": None,
    }


def test_nothing_written_outside_the_window_or_while_locked(tmp_path: Path) -> None:
    from app.voice.wake_candidates import record_candidate

    closed = _settings(tmp_path).model_copy(update={"wake_candidate_capture_until": ""})
    assert record_candidate(closed, _candidate(id="a1")) is None
    assert record_candidate(_settings(tmp_path), _candidate(id="a2"), privacy_locked=True) is None
    assert list(tmp_path.iterdir()) == []


# -- linking a session to its clip -------------------------------------------------


def test_session_labels_its_linked_clip_and_earlier_misses(tmp_path: Path) -> None:
    from app.voice.wake_candidates import record_candidate
    from app.voice.wake_labels import label_from_session

    settings = _settings(tmp_path)
    miss = record_candidate(settings, _candidate(id="m1", peak=0.5, fired=False))
    hit = record_candidate(settings, _candidate(id="h1"))
    started = datetime.now(UTC) + timedelta(seconds=1)
    session = _session("Mission Control, start a timer for ten minutes") | {
        "via_wake": True,
        "wake_candidate_id": "h1",
        "started_at": started.isoformat().replace("+00:00", "Z"),
    }
    assert set(label_from_session(settings, session)) == {
        hit.with_suffix(".json"),
        miss.with_suffix(".json"),
    }
    assert _sidecar(hit)["label"]["auto"] == "likely_true"
    assert _sidecar(miss)["label"]["auto"] == "probable_miss"


def test_a_false_wake_session_marks_nothing_as_missed(tmp_path: Path) -> None:
    from app.voice.wake_candidates import record_candidate
    from app.voice.wake_labels import label_from_session

    settings = _settings(tmp_path)
    miss = record_candidate(settings, _candidate(id="m1", peak=0.5, fired=False))
    hit = record_candidate(settings, _candidate(id="h1"))
    session = _session("", "abandoned") | {
        "via_wake": True,
        "wake_candidate_id": "h1",
        "started_at": datetime.now(UTC).isoformat(),
    }
    label_from_session(settings, session)
    assert _sidecar(hit)["label"]["auto"] == "likely_false"
    assert "label" not in _sidecar(miss)


# -- retention ------------------------------------------------------------------


def _clip(directory: Path, name: str, label: dict | None = None) -> Path:
    wav = directory / f"{name}.wav"
    wav.write_bytes(b"RIFF")
    if label is not None:
        wav.with_suffix(".json").write_text(json.dumps({"label": label}))
    return wav


def test_retention_order(tmp_path: Path) -> None:
    from app.voice.wake_candidates import prune

    keepers = [
        _clip(tmp_path, "20261201-000000-000-020-fired"),  # old, low, but fired
        _clip(tmp_path, "20261201-000001-000-031-cand", {"human": "false_wake"}),
        _clip(tmp_path, "20261201-000002-000-032-cand", {"auto": "probable_miss"}),
        _clip(tmp_path, "20261201-000003-000-033-cand", {"auto": "likely_false"}),
    ]
    low = _clip(tmp_path, "20261201-000009-000-034-cand")
    high = _clip(tmp_path, "20261201-000004-000-060-cand")
    labelled = _clip(tmp_path, "20261201-000005-000-035-cand", {"auto": "unknown"})
    old_name = _clip(tmp_path, "20261201-000006-cand")  # pre-score naming

    prune(tmp_path, 6)  # 8 clips: drop the two lowest unlabelled
    left = set(tmp_path.glob("*.wav"))
    assert old_name not in left and low not in left
    assert {high, labelled, *keepers} <= left

    prune(tmp_path, 4)  # then the other unlabelled, then the labelled one
    assert set(tmp_path.glob("*.wav")) == set(keepers)

    prune(tmp_path, 1)  # protected clips are never pruned, cap or not
    assert set(tmp_path.glob("*.wav")) == set(keepers)


# -- the human label endpoint ----------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_PRIVACY_MODE_PIN", "8426")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path))
    get_settings.cache_clear()
    return TestClient(app)


def test_human_label_marks_the_named_or_latest_fired_clip(
    client: TestClient, tmp_path: Path
) -> None:
    named = _clip(tmp_path, "20261201-000000-000-090-fired-aa1", {})
    latest = _clip(tmp_path, "20261201-000001-000-090-fired-bb2", {"auto": "likely_true"})
    _clip(tmp_path, "20261201-000002-000-040-cand-cc3", {})

    assert client.post("/api/voice/wake/label", json={"candidate_id": "aa1"}).status_code == 204
    assert _sidecar(named)["label"] == {"human": "false_wake"}
    assert client.post("/api/voice/wake/label", json={}).status_code == 204
    assert _sidecar(latest)["label"] == {"auto": "likely_true", "human": "false_wake"}
    # Nothing captured to label is not an error.
    assert client.post("/api/voice/wake/label", json={"candidate_id": "zz9"}).status_code == 204
    assert client.post("/api/voice/wake/label", json={"candidate_id": "../x"}).status_code == 422


def test_human_label_is_423_while_privacy_locked(client: TestClient, tmp_path: Path) -> None:
    clip = _clip(tmp_path, "20261201-000000-000-090-fired-aa1", {})
    client.post("/api/privacy/lock")
    assert client.post("/api/voice/wake/label", json={}).status_code == 423
    assert _sidecar(clip) == {"label": {}}


def test_human_label_is_gated_to_the_local_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", raising=False)
    assert TestClient(app).post("/api/voice/wake/label", json={}).status_code == 403


# -- triage ---------------------------------------------------------------------


def test_triage_joins_old_and_new_sidecars(tmp_path: Path) -> None:
    from scripts.wake_triage import main, triage

    wake, sessions = tmp_path / "wake", tmp_path / "sessions"
    wake.mkdir()
    sessions.mkdir()
    # Old format: no id, telemetry-only sidecar; and one with no sidecar at all.
    _clip(wake, "20261201-000000-000-095-fired")
    old = wake / "20261201-000001-000-050-cand.wav"
    old.write_bytes(b"RIFF")
    old.with_suffix(".json").write_text(json.dumps({"xvf": {"speaker_doa_deg": 40}}))
    new = _clip(wake, "20261202-000000-000-080-fired-ab12", {})
    new.with_suffix(".json").write_text(
        json.dumps(
            {
                "gate": {"decision": "hold", "reasons": ["agc:14"], "speaking": False},
                "label": {"auto": "likely_false", "signals": ["abandoned-empty"]},
                "provenance": {"model": {"file": "m.onnx", "sha256": "0123abcd"}},
            }
        )
    )
    miss = _clip(wake, "20261202-000001-000-040-cand-cd34", {"auto": "probable_miss"})
    (sessions / "20261202-000002-wake-gemini.json").write_text(
        json.dumps({"wake_candidate_id": "ab12", "outcome": "abandoned", "transcript": None})
    )
    (sessions / "20261202-000003-ptt-gemini.json").write_text(json.dumps({"outcome": "ok"}))

    rows = triage(wake, sessions)
    assert [r["wav"] for r in rows[:2]] == [str(new), str(miss)]
    top = rows[0]
    assert top["session_outcome"] == "abandoned" and top["session_wav"].endswith("gemini.wav")
    assert top["gate_decision"] == "hold" and top["model_sha256"] == "0123abcd"
    by_wav = {r["wav"]: r for r in rows}
    assert by_wav[str(old)]["doa_deg"] == 40 and by_wav[str(old)]["candidate_id"] == ""

    doubt = {"auto": "unknown", "signals": ["ok-with-request", "no-wake-phrase"]}
    flagged = _clip(wake, "20261202-000004-000-070-fired-ef56", doubt)
    assert triage(wake, sessions)[2]["wav"] == str(flagged)

    out = tmp_path / "triage.csv"
    main(["--wake-dir", str(wake), "--session-dir", str(sessions), "--out", str(out)])
    assert len(out.read_text().splitlines()) == 6
