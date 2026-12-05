"""XVF3800 direction / speech telemetry for wake-candidate logging.

Exploratory (docs/wake-word-cascade-plan.md): a background thread polls the
array's USB control interface (~10 Hz) for its beamformer's view of the room,
and each stage-1 wake candidate gets a summary of the samples covering its
clip. Logged only — nothing here decides whether a wake is accepted.

Fails open: without ``pyusb`` / ``libusb-package`` (``pip install -e '.[xvf]'``)
or the device, the poller notes why once and candidates simply carry no
telemetry. Reads run alongside the browser's audio stream (control transfers
use endpoint 0, not the audio interface).
"""

from __future__ import annotations

import json
import math
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol

from app.voice.trace import note

_VID = 0x2886
# Seeed v2.1.x firmware enumerates as 0x001A; the original "Flex" 6-channel firmware
# (v1.0.0, pre-2026-12-05) was 0x001E. Either is accepted so a reflash can go either way.
_PIDS = (0x001A, 0x001E)
_HISTORY_S = 8.0

# name: (resid, cmdid, count, struct code) — from Seeed's python_control/xvf_host.py.
_READS: dict[str, tuple[int, int, int, str]] = {
    # beam 1, beam 2, free-running beam, auto-select beam (radians)
    "AEC_AZIMUTH_VALUES": (33, 75, 4, "f"),
    # same four beams; > 0 means speech, larger is louder/closer
    "AEC_SPENERGY_VALUES": (33, 80, 4, "f"),
    # processed speaker DoA (NaN when neither fixed beam holds speech), auto-select DoA
    "AUDIO_MGR_SELECTED_AZIMUTHS": (35, 11, 2, "f"),
    # degrees 0..359, speech-detected flag
    "DOA_VALUE": (20, 18, 2, "H"),
    "PP_AGCGAIN": (17, 13, 1, "f"),
    "AEC_AECCONVERGED": (33, 3, 1, "i"),
}


@dataclass(frozen=True)
class Sample:
    at: float  # time.monotonic()
    azimuths: tuple[float, ...]
    energies: tuple[float, ...]
    speaker_doa: float  # radians, NaN without speech
    speech: bool
    agc_gain: float
    aec_converged: bool


class _Reader(Protocol):
    def read(self, name: str) -> tuple[Any, ...]: ...


class _UsbReader:
    """The vendor control-transfer protocol ``xvf_host.py`` uses, trimmed to reads."""

    def __init__(self) -> None:
        import libusb_package  # type: ignore[import-not-found]
        import usb.util  # type: ignore[import-not-found]

        dev = next(
            (d for pid in _PIDS if (d := libusb_package.find(idVendor=_VID, idProduct=pid))),
            None,
        )
        if dev is None:
            pids = "/".join(f"{pid:04x}" for pid in _PIDS)
            raise RuntimeError(f"no XVF3800 at {_VID:04x}:{pids}")
        self._dev = dev
        self._request = (
            usb.util.CTRL_IN | usb.util.CTRL_TYPE_VENDOR | usb.util.CTRL_RECIPIENT_DEVICE
        )

    def read(self, name: str) -> tuple[Any, ...]:
        resid, cmdid, count, code = _READS[name]
        size = struct.calcsize(code) * count + 1  # leading status byte
        for _ in range(20):
            response = bytes(
                self._dev.ctrl_transfer(self._request, 0, 0x80 | cmdid, resid, size, 500)
            )
            if response[0] == 0:
                return struct.unpack(f"<{count}{code}", response[1:size])
            if response[0] != 64:  # 64 = servicer busy, retry
                raise RuntimeError(f"{name}: status {response[0]}")
            time.sleep(0.005)
        raise RuntimeError(f"{name}: device stayed busy")


def read_sample(reader: _Reader, at: float) -> Sample:
    azimuths = reader.read("AEC_AZIMUTH_VALUES")
    energies = reader.read("AEC_SPENERGY_VALUES")
    selected = reader.read("AUDIO_MGR_SELECTED_AZIMUTHS")
    doa = reader.read("DOA_VALUE")
    return Sample(
        at=at,
        azimuths=tuple(azimuths),
        energies=tuple(energies),
        speaker_doa=selected[0],
        speech=bool(doa[1]),
        agc_gain=reader.read("PP_AGCGAIN")[0],
        aec_converged=bool(reader.read("AEC_AECCONVERGED")[0]),
    )


def _circular(angles: list[float]) -> tuple[float, float] | None:
    """Mean direction (degrees, 0..360) and circular spread (degrees) of radians."""
    if not angles:
        return None
    c = sum(math.cos(a) for a in angles) / len(angles)
    s = sum(math.sin(a) for a in angles) / len(angles)
    r = min(math.hypot(c, s), 1.0)
    spread = math.degrees(math.sqrt(max(-2 * math.log(r), 0.0))) if r > 1e-9 else 180.0
    return math.degrees(math.atan2(s, c)) % 360, spread


def summarize(samples: list[Sample]) -> dict[str, Any]:
    """Per-candidate features from the samples spanning its clip."""
    if not samples:
        return {"n": 0}
    n = len(samples)
    out: dict[str, Any] = {
        "n": n,
        "speech_frac": round(sum(s.speech for s in samples) / n, 2),
        "aec_converged_frac": round(sum(s.aec_converged for s in samples) / n, 2),
        "agc_gain_min": round(min(s.agc_gain for s in samples), 1),
        "agc_gain_max": round(max(s.agc_gain for s in samples), 1),
    }
    speaker = [s.speaker_doa for s in samples if not math.isnan(s.speaker_doa)]
    out["speaker_doa_frac"] = round(len(speaker) / n, 2)
    for key, angles in (("speaker", speaker), ("auto_beam", [s.azimuths[3] for s in samples])):
        stats = _circular(angles)
        if stats:
            out[f"{key}_doa_deg"] = round(stats[0])
            out[f"{key}_doa_spread_deg"] = round(stats[1], 1)
    # Speech energy: the loudest moment on any beam, and how much of the fixed
    # beams' total energy the stronger fixed beam holds (1.0 = one clear talker).
    out["energy_max"] = round(max(max(s.energies) for s in samples), 4)
    fixed = [s.energies[:2] for s in samples]
    total = sum(a + b for a, b in fixed)
    if total > 0:
        out["fixed_beam_dominance"] = round(
            max(sum(a for a, _ in fixed), sum(b for _, b in fixed)) / total, 2
        )
    out |= _beam_detail(samples)
    return out


def _beam_detail(samples: list[Sample]) -> dict[str, Any]:
    """Per-beam behaviour. The focused beams (1, 2) update slowly; the free-running
    beam is deliberately twitchy (it hunts for a new talker and catches noise);
    the auto-select beam — the one the kiosk listens on — switches between them,
    sometimes rapidly (XMOS XVF3800 user guide, "Using azimuth data")."""
    out: dict[str, Any] = {}
    for key, idx in (("focused1", 0), ("focused2", 1), ("free_beam", 2)):
        stats = _circular([s.azimuths[idx] for s in samples])
        if stats:
            out[f"{key}_deg"] = round(stats[0])
            out[f"{key}_spread_deg"] = round(stats[1], 1)
    # Which focused beam holds more speech energy, over samples where either has any.
    voiced = [s for s in samples if s.energies[0] + s.energies[1] > 0]
    if voiced:
        out["focused1_active_frac"] = round(
            sum(s.energies[0] >= s.energies[1] for s in voiced) / len(voiced), 2
        )
    # Auto-select beam: how often it jumps (> 20° between polls) and how much of
    # the clip it spent following the free-running beam rather than a focused one.
    auto = [s.azimuths[3] for s in samples]
    out["auto_hops"] = sum(_angle_gap(x, y) > 20 for x, y in zip(auto, auto[1:], strict=False))
    out["auto_on_free_frac"] = round(
        sum(
            _angle_gap(s.azimuths[3], s.azimuths[2]) < 2
            and min(
                _angle_gap(s.azimuths[3], s.azimuths[0]), _angle_gap(s.azimuths[3], s.azimuths[1])
            )
            >= 2
            for s in samples
        )
        / len(samples),
        2,
    )
    return out


def _angle_gap(a: float, b: float) -> float:
    """Smallest angle between two radian azimuths, in degrees."""
    d = math.degrees(abs(a - b)) % 360
    return min(d, 360 - d)


def sample_series(samples: list[Sample], end: float) -> list[dict[str, Any]]:
    """The raw per-poll readings, timed in ms relative to ``end`` (the candidate's
    arrival), for clip-level checks against the audio (alignment, beam hops)."""

    def deg(rad: float) -> float | None:
        return None if math.isnan(rad) else round(math.degrees(rad) % 360, 1)

    return [
        {
            "t_ms": round((s.at - end) * 1000),
            "speech": s.speech,
            "speaker_deg": deg(s.speaker_doa),
            "beam_deg": [deg(a) for a in s.azimuths],
            "beam_energy": [round(e) for e in s.energies],
            "agc": round(s.agc_gain, 2),
        }
        for s in samples
    ]


class XvfTelemetry:
    """Background poller with a short history of samples."""

    def __init__(
        self, reader_factory=_UsbReader, interval_s: float = 0.1, log_every_s: float = 0.0
    ) -> None:
        self._reader_factory = reader_factory
        self._interval = interval_s
        # Running beam log: a summary of every ``log_every_s`` of samples, so how
        # long a focused beam stays locked on a direction can be judged over
        # minutes, not just the few seconds around a candidate. 0 = off.
        self._log_every = log_every_s
        self._pending: list[Sample] = []
        self._samples: deque[Sample] = deque(maxlen=int(_HISTORY_S / interval_s) + 8)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="xvf-telemetry", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def window(self, seconds: float, end: float | None = None) -> list[Sample]:
        end = time.monotonic() if end is None else end
        with self._lock:
            return [s for s in self._samples if end - seconds <= s.at <= end]

    def _run(self) -> None:
        reader: _Reader | None = None
        failed = ""
        while not self._stop.is_set():
            try:
                reader = reader or self._reader_factory()
                started = time.monotonic()
                sample = read_sample(reader, started)
                with self._lock:
                    self._samples.append(sample)
                self._log_beams(sample)
                if failed:
                    note("wake: xvf telemetry recovered")
                    failed = ""
            except Exception as exc:  # noqa: BLE001 — unplugged, missing driver, ImportError…
                reader = None
                if str(exc) != failed:
                    note(f"wake: xvf telemetry unavailable: {exc}")
                    failed = str(exc)
                self._stop.wait(5.0)
                continue
            self._stop.wait(max(self._interval - (time.monotonic() - started), 0.0))

    def _log_beams(self, sample: Sample) -> None:
        if self._log_every <= 0:
            return
        self._pending.append(sample)
        if sample.at - self._pending[0].at >= self._log_every:
            note(f"wake: xvf beams {json.dumps(summarize(self._pending), separators=(',', ':'))}")
            self._pending = []


_telemetry: XvfTelemetry | None = None


def start_xvf_telemetry(log_every_s: float = 0.0) -> None:
    global _telemetry
    if _telemetry is None:
        _telemetry = XvfTelemetry(log_every_s=log_every_s)
        _telemetry.start()


def stop_xvf_telemetry() -> None:
    if _telemetry is not None:
        _telemetry.stop()


def candidate_window(clip_seconds: float) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Summary and raw per-poll series over the clip that just closed, or ``None``
    when not polling."""
    if _telemetry is None:
        return None
    end = time.monotonic()
    # The candidate POST arrives just after its clip ends; pad for that latency.
    samples = _telemetry.window(clip_seconds + 0.2, end)
    return summarize(samples), sample_series(samples, end)


def candidate_telemetry(clip_seconds: float) -> dict[str, Any] | None:
    """Summary over the clip that just closed, or ``None`` when not polling."""
    window = candidate_window(clip_seconds)
    return window[0] if window else None
