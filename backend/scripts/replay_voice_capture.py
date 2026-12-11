"""Replay a saved voice capture through the running backend's voice relay.

Feeds a ``voice-captures/*.wav`` (pre-roll + live mic, 24 kHz PCM16) to
``WS /api/voice/live`` at real-time pace, exactly as the kiosk would, then
prints every ``VoiceEvent`` the relay sends back with its arrival time — VAD
offsets, per-item transcripts, tool calls. Use it to see what the provider made
of a problem turn (2026-12-10: it showed a wake turn split into two transcribed
items).

    cd backend
    ./.venv/Scripts/python -m scripts.replay_voice_capture voice-captures/<clip>.wav
    ./.venv/Scripts/python -m scripts.replay_voice_capture <clip>.wav --surface kiosk

Needs the backend running (default ``http://localhost:8000``) with an Azure relay
provider selected. Tool calls are printed, never answered, so nothing on the
kiosk changes. It is a live provider call (small cost); nothing here runs in CI.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import time
import urllib.request
import wave

import websockets

CHUNK_S = 0.1
TRAILING_SILENCE_S = 1.5
SETTLE_S = 6.0


def _grant(api: str, surface: str) -> dict:
    request = urllib.request.Request(
        f"{api}/api/voice/token",
        data=json.dumps({"surface": surface}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as response:
        return json.load(response)


async def replay(path: str, api: str, surface: str) -> None:
    grant = _grant(api, surface)
    with wave.open(path) as w:
        pcm, rate = w.readframes(w.getnframes()), w.getframerate()
    events: list[tuple[int, dict]] = []
    t0 = time.monotonic()
    url = f"{api.replace('http', 'ws', 1)}/api/voice/live?ticket={grant['token']}"
    async with websockets.connect(url) as ws:

        async def receive() -> None:
            async for message in ws:
                frame = json.loads(message)
                if frame.get("type") == "audio":
                    frame = {"type": "audio"}
                events.append((round((time.monotonic() - t0) * 1000), frame))

        receiver = asyncio.create_task(receive())
        while not any(f.get("type") == "open" for _, f in events):
            await asyncio.sleep(0.02)
        events.clear()
        t0 = time.monotonic()

        async def send(chunk: bytes) -> None:
            await ws.send(json.dumps({"type": "audio", "data": base64.b64encode(chunk).decode()}))
            await asyncio.sleep(CHUNK_S)

        step = int(rate * CHUNK_S) * 2
        for i in range(0, len(pcm), step):
            await send(pcm[i : i + step])
        # The live mic keeps streaming room tone after the words; then end the turn.
        for _ in range(int(TRAILING_SILENCE_S / CHUNK_S)):
            await send(bytes(step))
        await ws.send(json.dumps({"type": "activity-end"}))
        await asyncio.sleep(SETTLE_S)
        receiver.cancel()

    print(f"endpointing: {grant.get('endpointing')}  (ms since first audio)")
    previous = None
    for ms, frame in events:
        if frame["type"] == "audio" and previous == "audio":
            continue  # one line per run of reply audio
        previous = frame["type"]
        print(ms, json.dumps(frame)[:200])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("wav", help="a voice-captures/*.wav file")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--surface", default="kiosk-wake", help="kiosk-wake (default) or kiosk")
    args = parser.parse_args()
    asyncio.run(replay(args.wav, args.api, args.surface))


if __name__ == "__main__":
    main()
