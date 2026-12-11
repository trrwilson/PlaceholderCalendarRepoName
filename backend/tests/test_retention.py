"""Voice data collection: disk budgets, eviction order, and pause / resume."""

import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.models import WakeCandidate
from app.voice import retention
from app.voice.collection import CollectionStore, get_collection_store

_WAV = 10_000  # bytes per test clip; sidecars are tiny beside it
_GB = 1024**3


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(retention, "note", lambda _line: None)


def _cap(clips: float) -> float:
    """A cap in GB worth ``clips`` test clips."""
    return clips * _WAV / _GB


def _settings(tmp_path: Path, **kw) -> Settings:
    return Settings(
        _env_file=None,
        wake_candidate_capture_enabled=True,
        wake_candidate_capture_dir=str(tmp_path / "wake"),
        voice_debug_capture_dir=str(tmp_path / "voice"),
        capture_min_free_gb=0,
        **kw,
    )


def _write(directory: Path, stem: str, sidecar: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wav = directory / f"{stem}.wav"
    wav.write_bytes(b"\0" * _WAV)
    wav.with_suffix(".json").write_text(json.dumps(sidecar))
    return wav


def _left(directory: Path) -> set[str]:
    return {p.stem for p in directory.glob("*.wav")}


def test_wake_clips_evict_least_valuable_first(tmp_path: Path) -> None:
    wake = tmp_path / "wake"
    _write(wake, "20261201-000000-000-020-fired-a1", {})  # old, low score, but fired
    _write(wake, "20261201-000001-000-031-cand-a2", {"label": {"human": "false_wake"}})
    _write(wake, "20261201-000002-000-032-cand-a3", {"label": {"auto": "likely_false"}})
    _write(
        wake, "20261201-000003-000-020-cand-a4", {"provenance": {"threshold": 0.4}}
    )  # 0.5 of its threshold
    _write(wake, "20261201-000004-000-040-cand-a5", {"provenance": {"threshold": 0.5}})  # 0.8×
    _write(
        wake, "20261209-000005-000-030-cand-a6", {"provenance": {"threshold": 0.5}}
    )  # 0.6, newest

    # 6 clips past a 4.5-clip cap: evict to 95% of it — the two weakest candidates.
    retention.enforce_wake(_settings(tmp_path, wake_candidate_capture_max_gb=_cap(4.5)))
    assert _left(wake) == {
        "20261201-000000-000-020-fired-a1",
        "20261201-000001-000-031-cand-a2",
        "20261201-000002-000-032-cand-a3",
        "20261201-000004-000-040-cand-a5",
    }

    # Then unlabelled fired, then auto-labelled; never the human-labelled clip.
    retention.enforce_wake(_settings(tmp_path, wake_candidate_capture_max_gb=_cap(0.5)))
    assert _left(wake) == {"20261201-000001-000-031-cand-a2"}
    assert retention.usage(wake).full


def test_evicting_a_wake_clip_drops_the_turn_it_opened(tmp_path: Path) -> None:
    wake, voice = tmp_path / "wake", tmp_path / "voice"
    _write(wake, "20261201-000000-000-020-cand-a1", {})
    _write(wake, "20261201-000001-000-090-fired-b2", {"label": {"human": "true_wake"}})
    _write(voice, "20261201-000000-500-wake-x", {"wake_candidate_id": "a1"})
    _write(voice, "20261201-000001-500-wake-x", {"wake_candidate_id": "b2"})

    retention.enforce_wake(_settings(tmp_path, wake_candidate_capture_max_gb=_cap(1.5)))
    assert _left(wake) == {"20261201-000001-000-090-fired-b2"}
    assert _left(voice) == {"20261201-000001-500-wake-x"}
    assert retention.usage(voice).used < 2 * _WAV  # the voice total was refreshed


def test_voice_turns_evict_routine_first_and_keep_human_judged(tmp_path: Path) -> None:
    wake, voice = tmp_path / "wake", tmp_path / "voice"
    _write(wake, "20261201-000000-000-090-fired-h1", {"label": {"human": "true_wake"}})
    _write(wake, "20261201-000000-000-090-fired-u1", {})
    _write(wake, "20261201-000000-000-090-fired-l1", {"label": {"auto": "likely_true"}})
    ok = {"outcome": "ok"}
    _write(voice, "20261201-000000-000-wake-human", {**ok, "wake_candidate_id": "h1"})
    _write(voice, "20261201-000001-000-wake-auto", {**ok, "wake_candidate_id": "l1"})
    _write(voice, "20261201-000002-000-wake-unlabelled", {**ok, "wake_candidate_id": "u1"})
    _write(voice, "20261201-000003-000-ptt-failed", {"outcome": "error", "failure_kind": "x"})
    _write(voice, "20261201-000004-000-ptt-routine", ok)
    _write(voice, "20261201-000005-000-wake-routine", {**ok, "wake_candidate_id": "gone"})

    retention.enforce_voice(_settings(tmp_path, voice_debug_capture_max_gb=_cap(4.5)))
    assert _left(voice) == {
        "20261201-000000-000-wake-human",
        "20261201-000001-000-wake-auto",
        "20261201-000002-000-wake-unlabelled",
        "20261201-000003-000-ptt-failed",
    }
    retention.enforce_voice(_settings(tmp_path, voice_debug_capture_max_gb=_cap(2.5)))
    assert _left(voice) == {"20261201-000000-000-wake-human", "20261201-000001-000-wake-auto"}


def test_running_total_tracks_writes_without_rescanning(tmp_path: Path) -> None:
    wake = tmp_path / "wake"
    first = _write(wake, "20261202-000000-000-020-cand-a1", {})
    assert retention.usage(wake).used > _WAV
    second = _write(wake, "20261201-000000-000-020-cand-a2", {})
    retention.record_write(wake, second, second.with_suffix(".json"))
    usage = retention.usage(wake)
    assert usage.used == sum(p.stat().st_size for p in wake.iterdir())
    assert usage.oldest == second.name and first.name > second.name
    status = retention.status(_settings(tmp_path), wake, 20.0)
    assert status["oldest"] == "2026-12-01" and status["max_bytes"] == 20 * _GB


def test_capture_skipped_below_the_free_disk_floor(tmp_path: Path) -> None:
    from app.voice.wake_candidates import record_candidate

    settings = _settings(tmp_path).model_copy(update={"capture_min_free_gb": 10**9})
    pcm = base64.b64encode(b"\0\0" * 1600).decode()
    candidate = WakeCandidate(provider="openwakeword", peak=0.9, threshold=0.5, fired=True, pcm=pcm)
    assert record_candidate(settings, candidate) is None
    assert not (tmp_path / "wake").exists()


# -- pause / resume ---------------------------------------------------------------


def test_pause_persists_across_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "collection.json"
    CollectionStore(path).set_paused(True)
    assert CollectionStore(path).paused
    (tmp_path / "bad.json").write_text("{nope")
    assert not CollectionStore(tmp_path / "bad.json").paused  # unreadable: collect


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_ENABLED", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path / "wake"))
    monkeypatch.setenv("MISSION_CONTROL_PRIVACY_MODE_PIN", "1234")
    get_settings.cache_clear()
    return TestClient(app)


def _candidate_body() -> dict:
    pcm = base64.b64encode(b"\0\0" * 1600).decode()
    return {"provider": "openwakeword", "peak": 0.9, "threshold": 0.5, "fired": True, "pcm": pcm}


def test_paused_collection_writes_nothing(client: TestClient, tmp_path: Path) -> None:
    status = client.put("/api/voice/collection", json={"paused": True}).json()
    assert status["paused"] is True and status["wake"]["enabled"] is True
    assert client.post("/api/voice/wake/candidate", json=_candidate_body()).status_code == 204
    assert not (tmp_path / "wake").exists()

    client.put("/api/voice/collection", json={"paused": False})
    client.post("/api/voice/wake/candidate", json=_candidate_body())
    assert len(list((tmp_path / "wake").glob("*.wav"))) == 1
    status = client.get("/api/voice/collection").json()
    assert status["paused"] is False and status["wake"]["used_bytes"] > 0


def test_pause_allowed_but_resume_refused_under_privacy(client: TestClient) -> None:
    assert client.post("/api/privacy/lock").status_code == 200
    assert client.put("/api/voice/collection", json={"paused": True}).status_code == 200
    assert client.put("/api/voice/collection", json={"paused": False}).status_code == 423
    assert get_collection_store().paused


def test_collection_endpoints_gated_to_local_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", raising=False)
    client = TestClient(app)
    assert client.get("/api/voice/collection").status_code == 403
    assert client.put("/api/voice/collection", json={"paused": True}).status_code == 403
