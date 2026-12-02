"""Backend wake-word detection for the ``azure`` provider.

The JavaScript Speech SDK cannot load a custom-keyword ``.table`` (its
``KeywordRecognitionModel`` factories are unimplemented stubs), so — unlike the
in-browser ``openwakeword`` detector — the kiosk cannot spot an Azure keyword on
its own. Instead the browser streams 16 kHz mono PCM16 to
``WS /api/voice/wake/azure`` and this module runs the native SDK's
``KeywordRecognizer`` against the ``.table``. Keyword spotting is fully
on-device: no Azure subscription key, no network. Only the audio crosses to the
backend (localhost / LAN — the same trust boundary as ``app/voice/relay.py``).

Wire protocol (JSON text frames):

* client -> backend: ``{"type": "audio", "pcm": "<base64 PCM16 16 kHz mono>"}``,
  ``{"type": "suspend"}`` (a voice turn is running — stop feeding the recogniser),
  ``{"type": "resume"}``.
* backend -> client: ``{"type": "wake", "score": <float>}`` on a detection,
  ``{"type": "error", "message": ...}`` if the recogniser fails.

The frontend owns the post-detection cooldown and the pre-roll buffer, exactly
as it does for ``openwakeword``; this side only answers "was the phrase just
said?".
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import wave
from array import array
from collections import deque
from datetime import datetime
from pathlib import Path

from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from app.config import get_settings
from app.models import ActivitySource
from app.presence import note_activity
from app.voice.trace import note

# 16 kHz mono PCM16 — fixed by the frontend downsample (`downsampleTo16k`) and
# what Azure custom-keyword models expect.
_SAMPLE_RATE = 16_000

# Level tracing (see `BurstTracker`). The keyword recogniser reports no score, so
# a missed "Mission Control" is otherwise invisible: these lines put the level of
# every sound burst the recogniser heard, and whether it fired, in the trace log.
_FRAME_SAMPLES = _SAMPLE_RATE // 10  # 100 ms analysis frames
_BURST_MIN_RMS = 0.01  # absolute floor for "something is happening"
_BURST_FLOOR_MULT = 4.0  # ...and at least this far above the sampled room floor
_BURST_HANG_FRAMES = 7  # 700 ms below the bar closes a burst
_BURST_MIN_FRAMES = 3  # shorter than 300 ms (a click, a clatter) is not logged
_BURST_MAX_FRAMES = 100  # continuous sound (a TV, an audiobook) is logged in 10 s chunks
_FLOOR_ALPHA = 0.05  # EMA weight for the room floor, updated on quiet frames only
# Temporary miss capture (`wake_miss_capture_until`): phrase-length bursts only,
# with a little lead-in so the start of "Mission" is kept.
_CLIP_PRE_FRAMES = 5  # 500 ms before the burst
_CLIP_MIN_FRAMES = 4  # 0.4 s
_CLIP_MAX_FRAMES = 30  # 3 s — longer is conversation or background, not a wake attempt


class BurstTracker:
    """Segments the wake stream into sound bursts and summarises each one.

    Fed raw PCM16 as it arrives; returns a one-line summary when a burst closes:
    duration, peak, loudest-frame RMS, the room floor before it, and whether the
    keyword fired during it. Pure — no I/O — so it is unit-testable.

    With ``keep_audio``, each phrase-length burst's PCM (plus a short lead-in) is
    queued on ``clips`` as ``(woke, pcm)`` for the relay to write out.
    """

    def __init__(self, keep_audio: bool = False) -> None:
        self.keep_audio = keep_audio
        self.clips: list[tuple[bool, bytes]] = []
        self._raw = b""
        self._lead: deque[bytes] = deque(maxlen=_CLIP_PRE_FRAMES)
        self._clip: list[bytes] = []
        self._pending: list[float] = []
        self.floor: float | None = None
        self._frames = 0
        self._quiet_run = 0
        self._peak = 0.0
        self._max_rms = 0.0
        self._woke = False

    def note_wake(self) -> None:
        self._woke = True

    def flush(self) -> str | None:
        """Close any open burst now (the feed is about to stop, e.g. a suspend)."""
        self._pending = []
        self._raw = b""
        return self._close() if self._frames else None

    def feed(self, pcm: bytes) -> list[str]:
        samples = array("h", pcm[: len(pcm) // 2 * 2])  # PCM16, native (little-endian) order
        self._pending.extend(v / 32768 for v in samples)
        self._raw += pcm[: len(samples) * 2]
        lines: list[str] = []
        while len(self._pending) >= _FRAME_SAMPLES:
            frame, self._pending = self._pending[:_FRAME_SAMPLES], self._pending[_FRAME_SAMPLES:]
            raw, self._raw = self._raw[: _FRAME_SAMPLES * 2], self._raw[_FRAME_SAMPLES * 2 :]
            if self.keep_audio:
                if self._frames:
                    self._clip.append(raw)
                else:
                    self._lead.append(raw)
            rms = math.sqrt(sum(v * v for v in frame) / len(frame))
            line = self._frame(rms, max(abs(v) for v in frame))
            if line:
                lines.append(line)
        return lines

    def _frame(self, rms: float, peak: float) -> str | None:
        bar = max(_BURST_MIN_RMS, (self.floor or 0.0) * _BURST_FLOOR_MULT)
        if rms >= bar:
            if self._frames == 0 and self.keep_audio:
                # The lead-in ends with this frame (appended to `_lead` above).
                self._clip = list(self._lead)
                self._lead.clear()
            self._frames += 1
            self._quiet_run = 0
            self._peak = max(self._peak, peak)
            self._max_rms = max(self._max_rms, rms)
            return self._close() if self._frames >= _BURST_MAX_FRAMES else None
        if self._frames == 0:
            if rms == 0.0:
                return None  # digital silence (stream start, a suspend) says nothing about the room
            prev = rms if self.floor is None else self.floor
            self.floor = prev + _FLOOR_ALPHA * (rms - prev)
            self._woke = False
            return None
        self._quiet_run += 1
        if self._quiet_run < _BURST_HANG_FRAMES:
            return None
        return self._close()

    def _close(self) -> str | None:
        line = None
        if self._frames >= _BURST_MIN_FRAMES:
            line = (
                f"wake relay: burst {self._frames / 10:.1f}s peak={self._peak:.3f} "
                f"rms={self._max_rms:.4f} floor={self.floor or 0.0:.5f} "
                f"wake={'YES' if self._woke else 'no'}"
            )
        if self.keep_audio and _CLIP_MIN_FRAMES <= self._frames <= _CLIP_MAX_FRAMES:
            self.clips.append((self._woke, b"".join(self._clip)))
        self._clip = []
        self._frames = self._quiet_run = 0
        self._peak = self._max_rms = 0.0
        self._woke = False
        return line


def _miss_capture_active(until: str, now: datetime | None = None) -> bool:
    """True while ``wake_miss_capture_until`` (local ISO time) is in the future."""
    if not until:
        return False
    try:
        return (now or datetime.now()) < datetime.fromisoformat(until)
    except ValueError:
        return False


def _write_clip(directory: Path, woke: bool, pcm: bytes, keep: int) -> Path:
    """Write one burst as a 16 kHz mono WAV and prune the oldest beyond ``keep``."""
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    path = directory / f"{stamp}-{'hit' if woke else 'miss'}.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(_SAMPLE_RATE)
        out.writeframes(pcm)
    if keep > 0:
        for old in sorted(directory.glob("*.wav"))[:-keep]:
            old.unlink(missing_ok=True)
    return path


async def _safe_send_json(ws: WebSocket, payload: dict) -> None:
    try:
        if ws.application_state == WebSocketState.CONNECTED:
            await ws.send_json(payload)
    except Exception:  # noqa: BLE001 - best effort; the socket is going away
        pass


async def run_wake_relay(client: WebSocket) -> None:
    """Spot the wake phrase in the kiosk's mic stream until either side closes.

    ``client`` must already be ``accept``-ed. Returns when the socket closes or
    the recogniser reports an unrecoverable error.
    """
    import azure.cognitiveservices.speech as speechsdk

    settings = get_settings()
    loop = asyncio.get_running_loop()
    events: asyncio.Queue[dict] = asyncio.Queue()

    stream_format = speechsdk.audio.AudioStreamFormat(
        samples_per_second=_SAMPLE_RATE, bits_per_sample=16, channels=1
    )
    push_stream = speechsdk.audio.PushAudioInputStream(stream_format=stream_format)
    audio_config = speechsdk.audio.AudioConfig(stream=push_stream)

    try:
        # Tier byte (offset 8, LE uint32): basic == 3, advanced == 6. The offline
        # KeywordRecognizer only matches basic tables; advanced ones load fine
        # but never fire (see frontend/public/models/wake/azure-advanced/README.md).
        with contextlib.suppress(Exception), open(settings.wake_word_azure_model_path, "rb") as fh:
            tier = int.from_bytes(fh.read(12)[8:12], "little")
            if tier not in (0, 3):
                note(
                    f"wake relay: {settings.wake_word_azure_model_path} looks like a "
                    f"tier-{tier} (advanced) keyword table — the offline recogniser will "
                    "not match it; use a basic-tier .table"
                )
        model = speechsdk.KeywordRecognitionModel(settings.wake_word_azure_model_path)
    except Exception as exc:  # noqa: BLE001 - a bad/missing .table is a config error
        note(f"wake relay: could not load keyword model: {exc}")
        await _safe_send_json(
            client, {"type": "error", "message": f"keyword model unavailable: {exc}"}
        )
        with contextlib.suppress(Exception):
            await client.close()
        return

    recognizer = speechsdk.KeywordRecognizer(audio_config)
    # Keep a reference to the in-flight recognition future so it is not GC'd
    # mid-operation. The `recognized` signal, not the future, is what we act on.
    pending: list[object] = []

    def _on_recognized(evt: speechsdk.KeywordRecognitionEventArgs) -> None:
        recognised = getattr(evt.result, "reason", None) == speechsdk.ResultReason.RecognizedKeyword
        if recognised:
            loop.call_soon_threadsafe(events.put_nowait, {"type": "wake"})

    def _on_canceled(evt: object) -> None:
        loop.call_soon_threadsafe(
            events.put_nowait, {"type": "error", "message": f"keyword recogniser canceled: {evt}"}
        )

    recognizer.recognized.connect(_on_recognized)
    recognizer.canceled.connect(_on_canceled)

    def _arm() -> None:
        pending.clear()
        pending.append(recognizer.recognize_once_async(model))

    _arm()
    note("wake relay: azure keyword recogniser armed")
    capture_dir = Path(settings.wake_miss_capture_dir)
    bursts = BurstTracker(keep_audio=_miss_capture_active(settings.wake_miss_capture_until))
    if bursts.keep_audio:
        note(
            f"wake relay: capturing phrase-length bursts to {capture_dir} until "
            f"{settings.wake_miss_capture_until}"
        )

    def _drain_clips() -> None:
        if not bursts.clips:
            return
        clips, bursts.clips = bursts.clips, []
        if not _miss_capture_active(settings.wake_miss_capture_until):
            bursts.keep_audio = False  # the window closed mid-session
            return
        for woke, pcm in clips:
            with contextlib.suppress(OSError):
                _write_clip(capture_dir, woke, pcm, settings.wake_miss_capture_keep)

    async def _pump_client() -> None:
        suspended = False
        suspended_at = 0.0
        while True:
            raw = await client.receive_text()
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = frame.get("type")
            if kind == "audio":
                if suspended:
                    continue
                pcm = frame.get("pcm")
                if isinstance(pcm, str) and pcm:
                    with contextlib.suppress(Exception):
                        data = base64.b64decode(pcm)
                        push_stream.write(data)
                        for line in bursts.feed(data):
                            note(line)
                        _drain_clips()
            elif kind == "suspend":
                if not suspended:
                    # A wake phrase spoken from here until `resumed` never reaches
                    # the recogniser — the window to check a "no response" against.
                    if line := bursts.flush():
                        note(line)
                    _drain_clips()
                    suspended_at = loop.time()
                    note("wake relay: suspended (voice turn)")
                suspended = True
            elif kind == "resume":
                if suspended:
                    note(f"wake relay: resumed after {loop.time() - suspended_at:.1f}s")
                suspended = False
            elif kind == "ping":
                # Keepalive (frontend/src/voice/wake/azureKeyword.ts): this
                # background socket can sit idle for a whole voice turn while
                # suspended, with no audio frames to prove it is still alive.
                await _safe_send_json(client, {"type": "pong"})

    async def _pump_events() -> None:
        while True:
            event = await events.get()
            if event["type"] == "wake":
                # The confirmed keyword itself is a presence signal — brightens
                # the panel the instant someone says "Mission Control", not
                # only once a full turn opens (docs/presence-module-plan.md).
                note_activity(ActivitySource.voice)
                bursts.note_wake()
                note("wake relay: keyword recognised")
                await _safe_send_json(client, {"type": "wake", "score": 1.0})
                # `recognize_once_async` completes on the first hit — re-arm so
                # the next "Mission Control" is heard too.
                _arm()
            else:
                note(f"wake relay: closing on recogniser error: {event.get('message')}")
                await _safe_send_json(client, event)
                return

    tasks = [asyncio.create_task(_pump_client()), asyncio.create_task(_pump_events())]
    opened_at = loop.time()
    try:
        done, pending_tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending_tasks:
            task.cancel()
        await asyncio.gather(*pending_tasks, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if isinstance(exc, WebSocketDisconnect):
                note(f"wake relay: client disconnected (code {exc.code})")
            elif exc and not isinstance(exc, asyncio.CancelledError):
                note(f"wake relay: {exc!r}")
    finally:
        # Session length is the tell for a reconnect loop: a healthy kiosk holds
        # one relay for hours, a failing one re-arms every few seconds.
        note(f"wake relay: closed after {loop.time() - opened_at:.1f}s")
        with contextlib.suppress(Exception):
            recognizer.stop_recognition_async().get()
        with contextlib.suppress(Exception):
            push_stream.close()
        await _safe_send_json(client, {"type": "closing"})
        with contextlib.suppress(Exception):
            if client.application_state == WebSocketState.CONNECTED:
                await client.close()
