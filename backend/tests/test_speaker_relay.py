import asyncio
import base64

from app.voice import relay
from app.voice.relay import _RelayTurn, _with_speaker_note
from app.voice.speaker_id import SpeakerGuess, speaker_note

NAMES = ("Sarah Shapro", "Travis Wilson", "Family Travel")
END = [{"type": "input_audio_buffer.commit"}, {"type": "response.create"}]


def _audio(n: int) -> dict:
    return {"type": "audio", "data": base64.b64encode(b"\x01\x00" * n).decode()}


def test_audio_is_buffered_and_capped(monkeypatch):
    monkeypatch.setattr(relay, "_SPEAKER_AUDIO_MAX_BYTES", 10)
    turn = _RelayTurn(audio=bytearray())
    frames = [{"type": "input_audio_buffer.append"}]
    assert asyncio.run(_with_speaker_note(_audio(4), frames, turn, None)) == frames
    asyncio.run(_with_speaker_note(_audio(4), frames, turn, None))
    assert len(turn.audio) == 10


def test_note_goes_between_commit_and_response_create():
    seen = {}

    def identify(pcm, rate):
        seen.update(n=len(pcm), rate=rate)
        return SpeakerGuess("sarah", "match", 0.7, 0.6)

    turn = _RelayTurn(audio=bytearray(b"\x00\x00" * 100))
    out = asyncio.run(_with_speaker_note({"type": "activity-end"}, END, turn, (identify, NAMES)))
    assert [f["type"] for f in out] == [
        "input_audio_buffer.commit",
        "conversation.item.create",
        "response.create",
    ]
    item = out[1]["item"]
    assert item["role"] == "system" and "Sarah" in item["content"][0]["text"]
    assert seen == {"n": 200, "rate": 24_000} and turn.audio == bytearray()


def test_no_note_without_an_answer_trigger_or_on_failure(monkeypatch):
    turn = _RelayTurn(audio=bytearray(b"\x00\x00"))
    commit_only = END[:1]
    assert (
        asyncio.run(_with_speaker_note({"type": "activity-end"}, commit_only, turn, None))
        == commit_only
    )

    def boom(pcm, rate):
        raise RuntimeError("model gone")

    out = asyncio.run(_with_speaker_note({"type": "activity-end"}, END, turn, (boom, NAMES)))
    assert out == END


def test_slow_guess_is_skipped(monkeypatch):
    import time

    monkeypatch.setattr(relay, "_SPEAKER_TIMEOUT_S", 0.05)

    def slow(pcm, rate):
        time.sleep(0.3)
        return SpeakerGuess("travis", "match")

    turn = _RelayTurn(audio=bytearray(b"\x00\x00"))
    assert (
        asyncio.run(_with_speaker_note({"type": "activity-end"}, END, turn, (slow, NAMES))) == END
    )


def test_speaker_note_names_the_calendar_owner():
    text = speaker_note(SpeakerGuess("travis", "match"), list(NAMES))
    assert "Travis (Travis Wilson's calendar)" in text
    assert "Robin" in speaker_note(SpeakerGuess("robin", "match"), list(NAMES))
    assert "could not be identified" in speaker_note(SpeakerGuess("unknown", "low_score"), [])
