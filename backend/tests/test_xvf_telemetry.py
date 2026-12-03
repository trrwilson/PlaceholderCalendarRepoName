"""Exploratory XVF3800 wake-candidate telemetry (``app/voice/xvf_telemetry.py``)."""

import math
import time

import pytest

from app.voice import xvf_telemetry
from app.voice.xvf_telemetry import Sample, XvfTelemetry, summarize


def _sample(at: float, doa_deg: float, *, speech=True, energies=(2.0, 0.5, 0.0, 2.0)) -> Sample:
    rad = math.radians(doa_deg)
    return Sample(
        at=at,
        azimuths=(rad, 0.0, 0.0, rad),
        energies=energies,
        speaker_doa=rad if speech else math.nan,
        speech=speech,
        agc_gain=32.0,
        aec_converged=False,
    )


def test_summary_of_a_steady_talker():
    out = summarize([_sample(i * 0.1, d) for i, d in enumerate([358, 2, 0, 359, 1])])
    assert out["n"] == 5
    assert out["speech_frac"] == 1.0
    assert out["speaker_doa_deg"] in (0, 360)  # wraps around north correctly
    assert out["speaker_doa_spread_deg"] < 3
    assert out["fixed_beam_dominance"] == 0.8


def test_summary_of_a_wandering_source_without_speech():
    samples = [
        _sample(i * 0.1, d, speech=False, energies=(0, 0, 0, 0))
        for i, d in enumerate([0, 90, 180, 270])
    ]
    out = summarize(samples)
    assert out["speech_frac"] == 0.0
    assert out["speaker_doa_frac"] == 0.0
    assert "speaker_doa_deg" not in out
    assert out["auto_beam_doa_spread_deg"] > 90
    assert "fixed_beam_dominance" not in out


def test_summary_of_nothing():
    assert summarize([]) == {"n": 0}


class _FakeReader:
    def read(self, name):
        return {
            "AEC_AZIMUTH_VALUES": (1.0, 2.0, 3.0, 1.0),
            "AEC_SPENERGY_VALUES": (1.0, 0.0, 0.0, 1.0),
            "AUDIO_MGR_SELECTED_AZIMUTHS": (1.0, 1.0),
            "DOA_VALUE": (57, 1),
            "PP_AGCGAIN": (32.0,),
            "AEC_AECCONVERGED": (1,),
        }[name]


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_poller_collects_a_window():
    poller = XvfTelemetry(reader_factory=_FakeReader, interval_s=0.01)
    poller.start()
    try:
        _wait_for(lambda: len(poller.window(1.0)) >= 3)
        assert poller.window(1.0)[0].speech
    finally:
        poller.stop()


def test_poller_fails_open_and_notes_once(monkeypatch: pytest.MonkeyPatch):
    lines: list[str] = []
    monkeypatch.setattr(xvf_telemetry, "note", lines.append)

    def missing():
        raise RuntimeError("no XVF3800")

    poller = XvfTelemetry(reader_factory=missing, interval_s=0.01)
    poller.start()
    try:
        _wait_for(lambda: lines)
        assert lines == ["wake: xvf telemetry unavailable: no XVF3800"]
        assert poller.window(10.0) == []
    finally:
        poller.stop()


def test_beam_detail_tracks_focused_beams_and_auto_select_hops():
    def beams(at, f1, f2, free, auto, e1, e2):
        r = [math.radians(d) for d in (f1, f2, free, auto)]
        return Sample(
            at=at,
            azimuths=tuple(r),
            energies=(e1, e2, 0.0, max(e1, e2)),
            speaker_doa=r[0],
            speech=True,
            agc_gain=20.0,
            aec_converged=False,
        )

    # Focused beams steady at 108 / 214; auto-select follows the free beam twice.
    out = summarize(
        [
            beams(0.0, 108, 214, 60, 108, 3.0, 0.0),
            beams(0.1, 108, 214, 75, 75, 3.0, 0.0),
            beams(0.2, 108, 214, 90, 108, 0.0, 1.0),
            beams(0.3, 108, 214, 90, 90, 0.0, 0.0),
        ]
    )
    assert (out["focused1_deg"], out["focused2_deg"]) == (108, 214)
    assert out["focused1_spread_deg"] == 0.0
    assert out["focused1_active_frac"] == 0.67
    assert out["auto_hops"] == 2  # 108->75->108; 108->90 is under 20 degrees
    assert out["auto_on_free_frac"] == 0.5


def test_sample_series_is_timed_relative_to_the_candidate():
    (row,) = xvf_telemetry.sample_series([_sample(9.75, 90, speech=False)], end=10.0)
    assert row["t_ms"] == -250
    assert row["speaker_deg"] is None
    assert row["beam_deg"][0] == 90.0
    assert row["speech"] is False


def test_running_beam_log_summarizes_each_period(monkeypatch: pytest.MonkeyPatch):
    lines: list[str] = []
    monkeypatch.setattr(xvf_telemetry, "note", lines.append)
    poller = XvfTelemetry(reader_factory=_FakeReader, log_every_s=1.0)
    for i in range(25):  # 0.0 .. 2.4 s at 10 Hz
        poller._log_beams(_sample(i / 10, 108.0))
    assert len(lines) == 2
    assert lines[0].startswith("wake: xvf beams {")
    assert '"focused1_deg":108' in lines[0] and '"n":11' in lines[0]


def test_running_beam_log_off_by_default(monkeypatch: pytest.MonkeyPatch):
    lines: list[str] = []
    monkeypatch.setattr(xvf_telemetry, "note", lines.append)
    poller = XvfTelemetry(reader_factory=_FakeReader)
    for i in range(50):
        poller._log_beams(_sample(i / 10, 108.0))
    assert lines == []
