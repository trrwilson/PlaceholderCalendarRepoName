"""Doubled replies: a display-only tool round the model already spoke through
ends the turn instead of asking for a second (restating) response."""

import asyncio
import json
from datetime import datetime

from app.voice import relay
from app.voice.prompt import build_system_instruction
from app.voice.relay import _maybe_request_answer, _RelayTurn, translate_client, translate_upstream


class _Sink:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def _round(turn: _RelayTurn, tools: list[str], *, speak: bool) -> None:
    translate_upstream({"type": "response.created", "response": {"id": "r1"}}, turn)
    if speak:
        translate_upstream({"type": "response.output_audio_transcript.delta", "delta": "Hi"}, turn)
        translate_upstream({"type": "response.output_audio.delta", "delta": "AA"}, turn)
    for i, name in enumerate(tools):
        translate_upstream(
            {"type": "response.function_call_arguments.done", "call_id": f"c{i}", "name": name},
            turn,
        )
    assert translate_upstream({"type": "response.done"}, turn) == []
    for i in range(len(tools)):
        out = translate_client({"type": "tool-response", "id": f"c{i}", "output": "{}"}, turn=turn)
        assert out[0]["item"]["type"] == "function_call_output"


def _resolve(turn: _RelayTurn, monkeypatch) -> tuple[list[dict], list[dict]]:
    upstream, to_kiosk = _Sink(), []

    async def capture(ws, payload):
        to_kiosk.append(payload)

    monkeypatch.setattr(relay, "_safe_send_json", capture)
    asyncio.run(_maybe_request_answer(upstream, turn, object()))
    return upstream.sent, to_kiosk


def test_display_only_round_after_speech_ends_the_turn(monkeypatch):
    turn = _RelayTurn()
    _round(turn, ["show_view", "highlight_event"], speak=True)
    upstream, to_kiosk = _resolve(turn, monkeypatch)
    assert upstream == []
    assert to_kiosk == [{"type": "generation-complete"}, {"type": "turn-complete"}]
    assert not turn.made_calls and not turn.tool_names  # round cleared


def test_display_only_round_without_speech_still_asks_for_an_answer(monkeypatch):
    turn = _RelayTurn()
    _round(turn, ["show_view"], speak=False)
    upstream, to_kiosk = _resolve(turn, monkeypatch)
    assert upstream == [{"type": "response.create"}] and to_kiosk == []


def test_mixed_or_data_rounds_are_unchanged(monkeypatch):
    for tools in (["show_view", "get_events"], ["start_timer"], ["set_night_mode"]):
        turn = _RelayTurn()
        _round(turn, tools, speak=True)
        upstream, to_kiosk = _resolve(turn, monkeypatch)
        assert upstream == [{"type": "response.create"}], tools
        assert to_kiosk == []


def test_speech_flag_resets_per_response():
    turn = _RelayTurn()
    translate_upstream({"type": "response.output_audio.delta", "delta": "AA"}, turn)
    translate_upstream({"type": "response.created", "response": {"id": "r2"}}, turn)
    assert turn.spoke is False


def test_response_lifecycle_is_logged_with_who_asked(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(relay, "note", lines.append)
    turn = _RelayTurn(requests_pending=1)
    relay._note_response({"type": "response.created", "response": {"id": "a"}}, turn)
    relay._note_response({"type": "response.created", "response": {"id": "b"}}, turn)
    relay._note_response(
        {"type": "response.done", "response": {"id": "b", "status": "completed"}}, turn
    )
    assert lines == [
        "voice relay: response.created id=a requested=yes",
        "voice relay: response.created id=b requested=NO",
        "voice relay: response.done id=b status=completed requested=NO",
    ]


def test_prompt_forbids_restating_after_a_display_tool():
    text = build_system_instruction(datetime(2026, 12, 3, 12, 0), ["Travis Wilson"])
    assert "need no spoken acknowledgement" in text
    assert "do not repeat or confirm it after one returns" in text
