"""Interim wake gate (``app/voice/wake_gate.py``, ``POST /api/voice/wake/verdict``)."""

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.voice.wake_gate import decide, in_sector, usable_direction


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _on() -> Settings:
    return Settings(wake_gate_enabled=True, wake_xvf_telemetry=True)


def _xvf(agc_min: float, energy: float, doa: float | None = None, spread: float = 5.0) -> dict:
    out = {"n": 26, "agc_gain_min": agc_min, "energy_max": energy}
    if doa is not None:
        out |= {"speaker_doa_deg": doa, "speaker_doa_spread_deg": spread}
    return out


# Labelled wake fires from the kiosk on 2026-12-02 (docs/wake-word-cascade-plan.md):
# (time, AGC min, peak speech energy, usable speaker direction or None).
REAL = [
    ("14:10:38", 6.7, 13.1e6, None),
    ("14:10:55", 4.4, 5.5e6, None),
    ("14:11:18", 5.8, 5.0e6, None),
    ("14:11:45", 4.6, 3.7e6, 244),  # "from the room behind"
    ("14:12:24", 4.7, 3.7e6, 124),
    ("14:12:46", 5.4, 2.5e6, 135),  # couch, audiobook playing
    ("14:55:51", 9.2, 5.4e6, None),  # kitchen, air fryer
    ("16:02:45", 7.5, 4.3e6, None),
    ("17:25:21", 4.1, 3.6e6, 120),
]
AUDIOBOOK_FIRED = [
    ("14:16:12", 26.9, 1.5e6),
    ("14:18:28", 17.1, 4.8e6),  # spoke a reply
    ("15:22:06", 22.3, 1.3e6),  # spoke a reply (Welsh hallucination)
    ("16:22:38", 12.1, 2.2e6),  # the closest call
    ("16:32:32", 16.2, 4.6e6),
    ("16:46:26", 27.6, 1.2e6),  # spoke a reply, then self-triggered
    ("17:00:46", 20.0, 2.2e6),  # same chain
    ("17:37:53", 18.1, 1.1e6),  # turned privacy mode on
]
SELF_TRIGGERS = [("16:46:37", 4.3, 14.6e6, 319), ("17:00:57", 5.2, 12.5e6, 342)]
# Real attempts close to the screen, kiosk silent, read from the speakers' side and
# were wrongly rejected while the sector rule applied at all times (18:42-18:43).
REAL_FROM_SPEAKER_SIDE = [
    ("18:42:47", 7.0, 13.1e6, 346),
    ("18:43:40", 7.6, 5.2e6, 331),
    ("18:43:44", 9.1, 10.8e6, 328),
]


@pytest.mark.parametrize(("when", "agc", "energy", "doa"), REAL)
def test_real_attempts_are_accepted(when, agc, energy, doa):
    assert decide(_on(), _xvf(agc, energy, doa), kiosk_speaking=False)[0] == "accept"


@pytest.mark.parametrize(("when", "agc", "energy"), AUDIOBOOK_FIRED)
def test_audiobook_fires_are_held_for_a_keyword(when, agc, energy):
    assert decide(_on(), _xvf(agc, energy), kiosk_speaking=False)[0] == "hold"


@pytest.mark.parametrize(("when", "agc", "energy", "doa"), SELF_TRIGGERS)
def test_self_triggers_are_rejected_by_direction_alone(when, agc, energy, doa):
    decision, reasons = decide(_on(), _xvf(agc, energy, doa), kiosk_speaking=True)
    assert decision == "reject"
    assert reasons[0].startswith("speaker-sector")


@pytest.mark.parametrize(("when", "agc", "energy", "doa"), REAL_FROM_SPEAKER_SIDE)
def test_speaker_side_is_not_rejected_while_the_kiosk_is_silent(when, agc, energy, doa):
    assert decide(_on(), _xvf(agc, energy, doa), kiosk_speaking=False)[0] == "accept"


def test_barge_in_is_judged_on_telemetry_not_rejected_outright():
    # A real barge-in over a reply: near talker, outside the speaker sector.
    assert decide(_on(), _xvf(4.0, 9e6, doa=124), kiosk_speaking=True)[0] == "accept"
    # The kiosk's own voice from the speakers is still rejected by direction.
    assert decide(_on(), _xvf(4.3, 14.6e6, doa=319), kiosk_speaking=True)[0] == "reject"


def test_fails_open_without_telemetry_or_when_off():
    assert decide(_on(), None, kiosk_speaking=False) == ("accept", ["no-telemetry"])
    assert decide(_on(), {"n": 0}, kiosk_speaking=False)[0] == "accept"
    assert decide(Settings(), _xvf(30, 1e5), kiosk_speaking=True) == ("accept", ["gate-off"])


def test_resting_and_wandering_directions_are_not_used():
    assert usable_direction({"speaker_doa_deg": 108, "speaker_doa_spread_deg": 0.0}) is None
    assert usable_direction({"speaker_doa_deg": 330, "speaker_doa_spread_deg": 90}) is None
    assert usable_direction({"speaker_doa_deg": 124, "speaker_doa_spread_deg": 0.3}) == 124


def test_sector_wraps_past_north():
    assert in_sector(350, 300, 360)
    assert in_sector(10, 340, 20)
    assert not in_sector(120, 340, 20)


def test_verdict_endpoint_traces_the_decision(monkeypatch: pytest.MonkeyPatch):
    import app.voice.wake_gate as gate
    import app.voice.xvf_telemetry as xvf

    lines: list[str] = []
    monkeypatch.setattr(gate, "note", lines.append)
    monkeypatch.setattr(xvf, "candidate_telemetry", lambda _s: _xvf(27.0, 1.2e6))
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_GATE_ENABLED", "true")
    monkeypatch.setenv("MISSION_CONTROL_WAKE_XVF_TELEMETRY", "true")

    response = TestClient(app).post(
        "/api/voice/wake/verdict", json={"provider": "openwakeword", "score": 0.78}
    )

    assert response.status_code == 200
    assert response.json() == {"decision": "hold", "reasons": ["agc:27.0", "energy:1200000.0"]}
    assert lines[0].startswith("wake: verdict decision=hold reasons=agc:27.0,energy:1200000.0 ")
    assert '"agc_gain_min":27.0' in lines[0]
