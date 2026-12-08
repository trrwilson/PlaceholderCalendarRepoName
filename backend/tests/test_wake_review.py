"""Wake clip review for the kiosk's Debug tab (``app/voice/wake_review.py``,
``/api/voice/wake/review``). Synthetic files only — no real audio."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.voice.wake_review import needs_review, review_snapshot, set_human

client = TestClient(app)


def _settings(tmp_path: Path, **kw) -> Settings:
    return Settings(
        _env_file=None,
        wake_candidate_capture_dir=str(tmp_path / "wake"),
        voice_debug_capture_dir=str(tmp_path / "sessions"),
        **kw,
    )


def _clip(tmp_path: Path, stem: str, label: dict, gate: dict | None = None) -> None:
    wake = tmp_path / "wake"
    wake.mkdir(exist_ok=True)
    (wake / f"{stem}.wav").write_bytes(b"RIFF")
    (wake / f"{stem}.json").write_text(json.dumps({"label": label, "gate": gate or {}}))


def _turn(tmp_path: Path, stem: str, candidate_id: str, user: str) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{stem}.wav").write_bytes(b"RIFF")
    meta = {"wake_candidate_id": candidate_id, "transcript": {"user": user, "assistant": "ok"}}
    (sessions / f"{stem}.json").write_text(json.dumps(meta))


DOUBT = {"auto": "unknown", "signals": ["ok-with-request", "no-wake-phrase"]}


def test_needs_review() -> None:
    assert needs_review(DOUBT, {})
    assert not needs_review(DOUBT | {"human": "false_wake"}, {})
    assert needs_review({"auto": "likely_true"}, {"decision": "reject"})
    assert not needs_review({"auto": "likely_true", "signals": ["ok-with-request"]}, {})
    assert not needs_review({"auto": "likely_false"}, {})


def test_snapshot_joins_transcripts_and_lists_recent_and_queue(tmp_path: Path) -> None:
    _clip(tmp_path, "20261204-115130-211-070-fired-aa1", DOUBT)
    _turn(tmp_path, "20261204-115147-000-wake-azure", "aa1", "running errands in athleisure")
    for n in range(4):
        _clip(tmp_path, f"20261204-12000{n}-000-090-fired-b{n}", {"auto": "likely_true"})
    _clip(tmp_path, "20261204-130000-000-040-cand-c1", DOUBT)  # never fired: not listed
    snap = review_snapshot(_settings(tmp_path))
    assert [i["id"] for i in snap["recent"]] == [
        "20261204-120003-000-090-fired-b3",
        "20261204-120002-000-090-fired-b2",
        "20261204-120001-000-090-fired-b1",
    ]
    (queued,) = snap["queue"]
    assert queued["transcript"] == "running errands in athleisure"
    assert queued["score"] == 0.7 and queued["has_session_audio"]
    assert queued["captured_at"] == "2026-12-04T11:51:30"


def test_judging_and_undo(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stem = "20261204-115130-211-070-fired-aa1"
    _clip(tmp_path, stem, DOUBT)
    judged = set_human(settings, stem, "false_wake")
    assert judged and judged["human_label"] == "false_wake" and not judged["needs_review"]
    assert review_snapshot(settings)["queue"] == []
    undone = set_human(settings, stem, None)
    assert undone and undone["human_label"] is None and undone["needs_review"]
    assert set_human(settings, "../etc/passwd", "true_wake") is None
    catted = set_human(settings, stem, "cat")
    assert catted and catted["human_label"] == "cat" and not catted["needs_review"]


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: str) -> None:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path / "wake"))
    monkeypatch.setenv("MISSION_CONTROL_VOICE_DEBUG_CAPTURE_DIR", str(tmp_path / "sessions"))
    for key, value in extra.items():
        monkeypatch.setenv(f"MISSION_CONTROL_{key}", value)
    get_settings.cache_clear()


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _env(monkeypatch, tmp_path)
    yield
    get_settings.cache_clear()


def test_api_round_trip(api: None, tmp_path: Path) -> None:
    stem = "20261204-115130-211-070-fired-aa1"
    _clip(tmp_path, stem, DOUBT)
    _turn(tmp_path, "20261204-115147-000-wake-azure", "aa1", "hello")
    assert client.get("/api/voice/wake/review").json()["queue"][0]["id"] == stem
    detail = client.get(f"/api/voice/wake/review/{stem}").json()
    assert detail["sidecar"]["label"]["signals"] == DOUBT["signals"]
    assert detail["session"]["file"] == "20261204-115147-000-wake-azure.json"
    audio = client.get(f"/api/voice/wake/review/{stem}/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert client.get(f"/api/voice/wake/review/{stem}/audio?turn=true").status_code == 200
    posted = client.post(f"/api/voice/wake/review/{stem}/label", json={"label": "true_wake"})
    assert posted.json()["human_label"] == "true_wake"
    assert client.get("/api/voice/wake/review/nope/audio").status_code == 404


def test_api_disabled_404s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, tmp_path, WAKE_REVIEW_ENABLED="false")
    assert client.get("/api/voice/wake/review").status_code == 404


def test_label_is_423_while_privacy_locked(api: None, monkeypatch: pytest.MonkeyPatch) -> None:
    class Locked:
        locked = True

    monkeypatch.setattr("app.api.get_privacy_store", lambda: Locked())
    resp = client.post("/api/voice/wake/review/x/label", json={"label": "true_wake"})
    assert resp.status_code == 423


def test_filters_select_and_count(tmp_path: Path) -> None:
    _clip(tmp_path, "20261204-100000-000-090-fired-t1", {"auto": "likely_true"})
    _clip(tmp_path, "20261204-100001-000-090-fired-f1", {"auto": "likely_false"})
    _clip(tmp_path, "20261204-100002-000-070-fired-q1", DOUBT)
    _clip(
        tmp_path, "20261204-100003-000-090-fired-h1", {"auto": "likely_true", "human": "true_wake"}
    )
    _clip(tmp_path, "20261204-100005-000-090-fired-k1", {"auto": "likely_false", "human": "cat"})
    _clip(tmp_path, "20261204-100004-000-040-cand-c1", {})
    settings = _settings(tmp_path)
    snap = review_snapshot(settings, "unlabelled")
    assert snap["counts"] == {
        "queue": 1,
        "unlabelled": 3,
        "likely_true": 1,
        "likely_false": 1,
        "unsure": 1,
        "not_fired": 1,
        "labelled": 2,
        "cat": 1,
    }
    assert [i["id"][-2:] for i in snap["queue"]] == ["q1", "f1", "t1"]
    assert [i["id"][-2:] for i in review_snapshot(settings, "labelled")["queue"]] == ["k1", "h1"]
    assert [i["id"][-2:] for i in review_snapshot(settings, "cat")["queue"]] == ["k1"]
    assert [i["id"][-2:] for i in review_snapshot(settings, "not_fired")["queue"]] == ["c1"]


def test_api_rejects_unknown_filter(api: None) -> None:
    assert client.get("/api/voice/wake/review?filter=bogus").status_code == 422
    assert client.get("/api/voice/wake/review?filter=labelled").json()["filter"] == "labelled"
