"""The ``azure`` wake provider's backend relay (``app/voice/wake_azure.py``).

The native Speech SDK is an optional dependency and does real keyword spotting
against a ``.table`` — neither is available in CI — so the SDK surface
``run_wake_relay`` touches is faked here. What is exercised is the relay's own
logic: arm the recogniser, stream client audio into the push stream, turn a
``recognized`` callback into a ``{"type": "wake"}`` frame, and re-arm.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import types
from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.config import get_settings


class _Signal:
    def __init__(self) -> None:
        self._cbs: list = []

    def connect(self, cb) -> None:
        self._cbs.append(cb)

    def fire(self, evt) -> None:
        for cb in self._cbs:
            cb(evt)


class _FakePush:
    def __init__(self, stream_format=None) -> None:
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, buffer: bytes) -> None:
        self.writes.append(buffer)

    def close(self) -> None:
        self.closed = True


class _FakeKeywordRecognizer:
    last: _FakeKeywordRecognizer | None = None

    def __init__(self, audio_config=None) -> None:
        self.audio_config = audio_config
        self.recognized = _Signal()
        self.canceled = _Signal()
        self.arm_calls = 0
        self.stopped = False
        _FakeKeywordRecognizer.last = self

    def recognize_once_async(self, model):
        self.arm_calls += 1
        return SimpleNamespace(get=lambda: None)

    def stop_recognition_async(self):
        self.stopped = True
        return SimpleNamespace(get=lambda: None)


@pytest.fixture
def fake_speechsdk(monkeypatch: pytest.MonkeyPatch):
    _FakeKeywordRecognizer.last = None
    speechsdk = types.ModuleType("azure.cognitiveservices.speech")
    speechsdk.ResultReason = SimpleNamespace(RecognizedKeyword="RecognizedKeyword")
    speechsdk.KeywordRecognitionModel = lambda path: ("model", path)
    speechsdk.KeywordRecognizer = _FakeKeywordRecognizer
    speechsdk.audio = SimpleNamespace(
        AudioStreamFormat=lambda **kw: ("fmt", kw),
        PushAudioInputStream=_FakePush,
        AudioConfig=lambda stream: ("cfg", stream),
    )
    azure_pkg = types.ModuleType("azure")
    cs_pkg = types.ModuleType("azure.cognitiveservices")
    monkeypatch.setitem(sys.modules, "azure", azure_pkg)
    monkeypatch.setitem(sys.modules, "azure.cognitiveservices", cs_pkg)
    monkeypatch.setitem(sys.modules, "azure.cognitiveservices.speech", speechsdk)
    get_settings.cache_clear()
    return speechsdk


class _FakeWS:
    """A minimal accepted client socket. ``script`` items are dicts to deliver as
    JSON frames, or callables invoked for their side effect (then a benign audio
    frame is delivered)."""

    def __init__(self, script: list) -> None:
        self._script = iter(script)
        self.sent: list[dict] = []
        self.application_state = WebSocketState.CONNECTED
        self.closed = False

    async def receive_text(self) -> str:
        await asyncio.sleep(0)  # let the other pump run
        try:
            item = next(self._script)
        except StopIteration:
            raise WebSocketDisconnect(code=1000) from None
        if callable(item):
            item()
            return json.dumps({"type": "audio", "pcm": ""})
        return json.dumps(item)

    async def send_json(self, payload: dict) -> None:
        await asyncio.sleep(0)
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True
        self.application_state = WebSocketState.DISCONNECTED


async def test_relay_turns_a_recognition_into_a_wake_frame_and_re_arms(fake_speechsdk) -> None:
    from app.voice.wake_azure import run_wake_relay

    def detect() -> None:
        evt = SimpleNamespace(result=SimpleNamespace(reason="RecognizedKeyword"))
        _FakeKeywordRecognizer.last.recognized.fire(evt)

    ws = _FakeWS(
        [
            {"type": "audio", "pcm": "AAA="},
            detect,
            {"type": "audio", "pcm": ""},
            {"type": "audio", "pcm": ""},
        ]
    )
    await asyncio.wait_for(run_wake_relay(ws), timeout=2)

    assert {"type": "wake", "score": 1.0} in ws.sent
    assert {"type": "closing"} in ws.sent
    # armed once at start, once more after the detection
    assert _FakeKeywordRecognizer.last.arm_calls >= 2
    assert _FakeKeywordRecognizer.last.stopped is True


async def test_relay_confirmed_keyword_notes_presence_activity(fake_speechsdk) -> None:
    """The confirmed keyword itself is a presence signal — see
    docs/presence-module-plan.md and app/presence/__init__.py's note_activity."""
    from app.models import PresenceScope
    from app.presence import get_presence_aggregator
    from app.voice.wake_azure import run_wake_relay

    def detect() -> None:
        evt = SimpleNamespace(result=SimpleNamespace(reason="RecognizedKeyword"))
        _FakeKeywordRecognizer.last.recognized.fire(evt)

    ws = _FakeWS([detect, {"type": "audio", "pcm": ""}])
    await asyncio.wait_for(run_wake_relay(ws), timeout=2)

    kiosk_state = get_presence_aggregator().state(PresenceScope(kind="kiosk", id="kiosk"))
    assert kiosk_state.present is True


async def test_relay_ignores_a_non_keyword_result(fake_speechsdk) -> None:
    from app.voice.wake_azure import run_wake_relay

    def non_detect() -> None:
        evt = SimpleNamespace(result=SimpleNamespace(reason="NoMatch"))
        _FakeKeywordRecognizer.last.recognized.fire(evt)

    ws = _FakeWS([non_detect, {"type": "audio", "pcm": ""}])
    await asyncio.wait_for(run_wake_relay(ws), timeout=2)

    assert not any(m.get("type") == "wake" for m in ws.sent)


async def test_relay_replies_to_a_keepalive_ping(fake_speechsdk) -> None:
    """frontend/src/voice/wake/azureKeyword.ts pings while suspended (a whole
    voice turn can pass with no audio frames to otherwise prove the socket is
    still alive); the relay must answer so a silently-dead connection is
    distinguishable from a quiet one."""
    from app.voice.wake_azure import run_wake_relay

    ws = _FakeWS([{"type": "ping"}, {"type": "audio", "pcm": ""}])
    await asyncio.wait_for(run_wake_relay(ws), timeout=2)

    assert {"type": "pong"} in ws.sent


async def test_relay_forwards_audio_into_the_push_stream(fake_speechsdk) -> None:
    from app.voice.wake_azure import run_wake_relay

    payload = base64.b64encode(b"\x01\x02\x03\x04").decode()
    ws = _FakeWS(
        [
            {"type": "audio", "pcm": payload},
            {"type": "suspend"},
            {"type": "audio", "pcm": payload},
        ]
    )
    await asyncio.wait_for(run_wake_relay(ws), timeout=2)

    push = _FakeKeywordRecognizer.last.audio_config[1]  # ("cfg", <push stream>)
    # first frame written; the one after `suspend` is dropped
    assert push.writes == [b"\x01\x02\x03\x04"]


# -- level tracing (BurstTracker) ------------------------------------------


def _tone(seconds: float, amplitude: float) -> bytes:
    import math
    from array import array

    n = int(16_000 * seconds)
    return array("h", (int(amplitude * 32767 * math.sin(i * 0.3)) for i in range(n))).tobytes()


def test_burst_tracker_summarises_a_burst_once_it_goes_quiet() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker()
    assert tracker.feed(_tone(1.0, 0.001)) == []  # room floor only
    assert tracker.feed(_tone(1.0, 0.3)) == []  # still talking
    lines = tracker.feed(_tone(1.0, 0.001))
    assert len(lines) == 1
    assert "burst 1.0s" in lines[0] and "peak=0.300" in lines[0] and "wake=no" in lines[0]


def test_burst_tracker_marks_a_burst_the_keyword_fired_in() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker()
    tracker.feed(_tone(0.5, 0.001) + _tone(0.8, 0.2))
    tracker.note_wake()
    (line,) = tracker.feed(_tone(1.0, 0.001))
    assert "wake=YES" in line


def test_burst_tracker_ignores_clicks_and_quiet_rooms() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker()
    assert tracker.feed(_tone(1.0, 0.001) + _tone(0.1, 0.5) + _tone(1.0, 0.001)) == []
    assert tracker.feed(_tone(3.0, 0.005)) == []


def test_burst_tracker_chunks_continuous_sound_and_skips_digital_silence() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker()
    assert tracker.feed(bytes(32_000)) == []  # 1 s of exact zeros: no floor sampled
    assert tracker.floor is None
    lines = tracker.feed(_tone(25.0, 0.2))  # an audiobook that never pauses
    assert len(lines) == 2 and all("burst 10.0s" in line for line in lines)


async def test_relay_traces_the_suspended_window(fake_speechsdk, monkeypatch) -> None:
    import app.voice.wake_azure as wake_azure

    lines: list[str] = []
    monkeypatch.setattr(wake_azure, "note", lines.append)
    loud = base64.b64encode(_tone(1.0, 0.3)).decode()
    ws = _FakeWS([{"type": "audio", "pcm": loud}, {"type": "suspend"}, {"type": "resume"}])
    await asyncio.wait_for(wake_azure.run_wake_relay(ws), timeout=2)

    # The open burst is closed at the suspend, then the deaf window is bracketed.
    i = next(n for n, line in enumerate(lines) if line.startswith("wake relay: burst"))
    assert lines[i + 1] == "wake relay: suspended (voice turn)"
    assert lines[i + 2].startswith("wake relay: resumed after ")


def test_burst_tracker_flush_closes_an_open_burst() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker()
    tracker.feed(_tone(0.5, 0.001) + _tone(0.6, 0.3))
    assert "burst 0.6s" in (tracker.flush() or "")
    assert tracker.flush() is None


def test_burst_tracker_keeps_phrase_length_clips_with_lead_in() -> None:
    from app.voice.wake_azure import BurstTracker

    tracker = BurstTracker(keep_audio=True)
    tracker.feed(_tone(1.0, 0.001) + _tone(0.8, 0.3))
    tracker.note_wake()
    tracker.feed(_tone(1.0, 0.001))
    (woke, pcm) = tracker.clips[0]
    assert woke is True
    # 0.5 s lead-in (incl. the first loud frame) + the rest of the burst + the hang.
    assert 1.5 * 32_000 <= len(pcm) <= 2.1 * 32_000


def test_burst_tracker_skips_long_bursts_and_keeps_nothing_by_default() -> None:
    from app.voice.wake_azure import BurstTracker

    talker = BurstTracker(keep_audio=True)
    talker.feed(_tone(0.5, 0.001) + _tone(5.0, 0.3) + _tone(1.0, 0.001))
    assert talker.clips == []  # 5 s is conversation, not a wake attempt

    default = BurstTracker()
    default.feed(_tone(0.5, 0.001) + _tone(0.8, 0.3) + _tone(1.0, 0.001))
    assert default.clips == []


def test_miss_capture_window_and_pruning(tmp_path) -> None:
    from datetime import datetime

    from app.voice.wake_azure import _miss_capture_active, _write_clip

    now = datetime(2026, 12, 1, 12, 0)
    assert _miss_capture_active("2026-12-02T12:00", now)
    assert not _miss_capture_active("2026-12-01T11:00", now)
    assert not _miss_capture_active("", now)
    assert not _miss_capture_active("not a time", now)

    for _ in range(4):
        _write_clip(tmp_path, False, b"\0\0" * 160, keep=3)
    assert len(list(tmp_path.glob("*-miss.wav"))) == 3
