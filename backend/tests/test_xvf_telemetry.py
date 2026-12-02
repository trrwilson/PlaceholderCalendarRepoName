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
