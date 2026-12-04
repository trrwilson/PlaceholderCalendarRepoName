"""Replay recorded kiosk turns into a Gemini Live model and time the reply.

Exploratory probe for evaluating a new Live model with the production session
config (system prompt, tools, VAD) without touching the kiosk. Tool calls get a
canned ``{"ok": true}`` so the model can finish its turn.

    cd backend
    ./.venv/Scripts/python -m scripts.probe_gemini_live gemini-4-live voice-captures/<clip>.wav ...
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path.cwd()))

from app.config import Settings  # noqa: E402
from app.voice.providers.gemini import _build_client, _live_config  # noqa: E402

_IN_RATE = 16_000
_CHUNK_S = 0.1


def _load_pcm16k(path: Path) -> bytes:
    with wave.open(str(path)) as w:
        rate, data = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), np.int16)
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels())[:, 0]
    n = int(len(data) * _IN_RATE / rate)
    out = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data)
    return out.astype(np.int16).tobytes()


async def _probe(model: str, clip: Path) -> dict:
    from google.genai import types

    settings = Settings(gemini_live_model=model)
    client = _build_client(settings.gemini_api_key, settings.gemini_live_api_version)
    config = _live_config(settings, ["Family"], datetime.now(), None)
    pcm = _load_pcm16k(clip)
    marks: dict[str, float] = {}
    said, heard, calls, other = [], [], [], set()
    t0 = time.monotonic()

    def mark(name: str) -> None:
        marks.setdefault(name, round(time.monotonic() - t0, 2))

    async with client.aio.live.connect(model=model, config=config) as session:
        mark("connected")
        step = int(_IN_RATE * _CHUNK_S) * 2

        async def send() -> None:
            for i in range(0, len(pcm), step):
                await session.send_realtime_input(
                    audio=types.Blob(data=pcm[i : i + step], mime_type=f"audio/pcm;rate={_IN_RATE}")
                )
                await asyncio.sleep(_CHUNK_S)
            # Trailing silence so server VAD can endpoint, then the explicit end.
            silence = b"\0" * step
            for _ in range(10):
                await session.send_realtime_input(
                    audio=types.Blob(data=silence, mime_type=f"audio/pcm;rate={_IN_RATE}")
                )
                await asyncio.sleep(_CHUNK_S)
            mark("audio-sent")
            await session.send_realtime_input(audio_stream_end=True)

        sender = asyncio.create_task(send())
        try:
            async with asyncio.timeout(30):
                done = False
                while not done:  # `receive()` returns at each turn end
                    async for msg in session.receive():
                        sc = msg.server_content
                        if msg.tool_call:
                            mark("tool-call")
                            for fc in msg.tool_call.function_calls:
                                calls.append(
                                    {
                                        "name": fc.name,
                                        "args": fc.args,
                                        "t": round(time.monotonic() - t0, 2),
                                    }
                                )
                            await session.send_tool_response(
                                function_responses=[
                                    types.FunctionResponse(
                                        id=fc.id, name=fc.name, response={"ok": True}
                                    )
                                    for fc in msg.tool_call.function_calls
                                ]
                            )
                        if sc:
                            if sc.input_transcription and sc.input_transcription.text:
                                mark("input-transcript")
                                heard.append(sc.input_transcription.text)
                            if sc.output_transcription and sc.output_transcription.text:
                                said.append(sc.output_transcription.text)
                            if sc.model_turn and any(
                                p.inline_data for p in sc.model_turn.parts or []
                            ):
                                mark("audio-first")
                            if sc.generation_complete:
                                mark("generation-complete")
                            if sc.interrupted:
                                mark("interrupted")
                            if sc.turn_complete:
                                # A turn that only made tool calls is followed by the
                                # answer turn once our responses land; wait for it.
                                turns = marks.setdefault("turns", [])
                                turns.append(round(time.monotonic() - t0, 2))
                                if not calls or len(turns) > 1 or said:
                                    done = True
                                    break
                        for field in (
                            "go_away",
                            "session_resumption_update",
                            "tool_call_cancellation",
                        ):
                            if getattr(msg, field, None):
                                other.add(field)
        except TimeoutError:
            mark("timeout")
        sender.cancel()
    return {
        "model": model,
        "clip": clip.name,
        "clip_s": round(len(pcm) / 2 / _IN_RATE, 2),
        "marks": marks,
        "heard": "".join(heard).strip(),
        "said": "".join(said).strip(),
        "calls": calls,
        "other": sorted(other),
    }


async def main() -> None:
    model, *clips = sys.argv[1:]
    for clip in clips:
        try:
            print(json.dumps(await _probe(model, Path(clip)), default=str))
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(json.dumps({"model": model, "clip": clip, "error": repr(exc)[:400]}))


if __name__ == "__main__":
    asyncio.run(main())
