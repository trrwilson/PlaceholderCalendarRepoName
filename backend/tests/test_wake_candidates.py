"""Wake-word cascade stage 1: candidate trace lines and the temporary capture
(``app/voice/wake_candidates.py``, ``POST /api/voice/wake/candidate``)."""

import base64
import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import app.voice.wake_candidates as wake_candidates

    out: list[str] = []
    monkeypatch.setattr(wake_candidates, "note", out.append)
    return out


def _body(**overrides) -> dict:
    pcm = base64.b64encode(b"\x01\x00" * 16_000).decode()  # 1 s
    return {
        "provider": "openwakeword",
        "peak": 0.42,
        "threshold": 0.8,
        "fired": False,
        "pcm": pcm,
    } | overrides


def test_candidate_is_traced_and_not_captured_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path, lines: list[str]
) -> None:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path))
    response = TestClient(app).post("/api/voice/wake/candidate", json=_body())
    assert response.status_code == 204
    assert lines == ["wake: candidate provider=openwakeword peak=0.420 threshold=0.80 fired=no"]
    assert list(tmp_path.iterdir()) == []


def test_candidate_audio_is_written_while_the_capture_window_is_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path, lines: list[str]
) -> None:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_UNTIL", "2999-01-01T00:00")
    client = TestClient(app)
    assert (
        client.post("/api/voice/wake/candidate", json=_body(peak=0.97, fired=True)).status_code
        == 204
    )
    (clip,) = tmp_path.glob("*.wav")
    assert clip.name.endswith("-097-fired.wav")
    assert "fired=YES" in lines[0]


def test_candidate_capture_skipped_while_privacy_locked(tmp_path, lines: list[str]) -> None:
    from app.config import Settings
    from app.models import WakeCandidate
    from app.voice.wake_candidates import record_candidate

    settings = Settings(
        wake_candidate_capture_until="2999-01-01T00:00", wake_candidate_capture_dir=str(tmp_path)
    )
    assert record_candidate(settings, WakeCandidate(**_body()), privacy_locked=True) is None
    assert list(tmp_path.iterdir()) == []
    assert len(lines) == 1  # still traced


def test_candidate_endpoint_gated_to_local_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", raising=False)
    assert TestClient(app).post("/api/voice/wake/candidate", json=_body()).status_code == 403


def test_capture_window_and_pruning(tmp_path) -> None:
    from app.voice.wake_candidates import capture_active, write_clip

    now = datetime(2026, 12, 1, 12, 0)
    assert capture_active("2026-12-02T12:00", now)
    assert not capture_active("2026-12-01T11:00", now)
    assert not capture_active("", now)
    assert not capture_active("not a time", now)

    for _ in range(4):
        write_clip(tmp_path, "cand", b"\0\0" * 160, keep=3)
    assert len(list(tmp_path.glob("*-cand.wav"))) == 3


def test_candidate_carries_xvf_telemetry(
    monkeypatch: pytest.MonkeyPatch, tmp_path, lines: list[str]
) -> None:
    import app.voice.xvf_telemetry as xvf

    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_XVF_TELEMETRY", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_UNTIL", "2999-01-01T00:00")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_DIR", str(tmp_path))
    series = [{"t_ms": -100, "speech": True}]
    monkeypatch.setattr(
        xvf, "candidate_window", lambda _s: ({"n": 3, "speaker_doa_deg": 108}, series)
    )

    response = TestClient(app).post("/api/voice/wake/candidate", json=_body())

    assert response.status_code == 204
    assert lines[-1].endswith('xvf={"n":3,"speaker_doa_deg":108}')
    (sidecar,) = tmp_path.glob("*.json")
    saved = json.loads(sidecar.read_text())
    assert saved["xvf"] == {"n": 3, "speaker_doa_deg": 108}
    assert saved["samples"] == series
