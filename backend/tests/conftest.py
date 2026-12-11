import pytest

from app.api import _build_provider
from app.config import Settings, get_settings
from app.display import reset_display_store
from app.eufy import reset_eufy_service
from app.lists import reset_list_store
from app.notes import reset_note_store
from app.presence import reset_presence
from app.privacy import reset_privacy_store
from app.timers import reset_timer_store
from app.todo import reset_todo_service
from app.voice import reset_voice_token_cache, retention
from app.voice.collection import reset_collection_store
from app.voice.local.session import reset_local_tickets, reset_recognizer
from app.voice.providers import reset_provider_override
from app.voice.relay import reset_relay_tickets
from app.voice.wake import reset_invoke_gate_enabled_override, reset_wake_provider_override


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch: pytest.MonkeyPatch):
    """Keep tests hermetic: never read a developer's local ``backend/.env``.

    ``Settings`` loads ``.env`` relative to the working directory, which is
    ``backend/`` when pytest runs — so a real local config (a linked calendar, a
    Gemini key, voice enabled) would otherwise leak in. Individual tests still set
    what they need via ``monkeypatch.setenv`` / ``Settings(_env_file=None, ...)``.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # Lists and privacy state persist to JSON files by default; keep tests off
    # disk unless one explicitly builds a store with a path.
    monkeypatch.setenv("MISSION_CONTROL_LISTS_FILE", "")
    monkeypatch.setenv("MISSION_CONTROL_NOTES_FILE", "")
    monkeypatch.setenv("MISSION_CONTROL_PRIVACY_STATE_FILE", "")
    monkeypatch.setenv("MISSION_CONTROL_TODO_STATE_FILE", "")
    monkeypatch.setenv("MISSION_CONTROL_VOICE_TRACE_FILE", "")
    monkeypatch.setenv("MISSION_CONTROL_COLLECTION_STATE_FILE", "")
    # A CI runner's disk may be small; the free-space floor is tested directly.
    monkeypatch.setenv("MISSION_CONTROL_CAPTURE_MIN_FREE_GB", "0")
    # `host_local_camera` defaults on (app/config.py — an opt-out, not an
    # opt-in) so a plain dev/prod run just opens the webcam. Force it off here
    # regardless: a `with TestClient(app) as client:` test runs the real
    # lifespan, and pytest/CI must never touch actual camera hardware. A test
    # that specifically wants the camera path sets this itself.
    monkeypatch.setenv("MISSION_CONTROL_HOST_LOCAL_CAMERA", "false")
    get_settings.cache_clear()
    _build_provider.cache_clear()
    reset_timer_store()
    reset_todo_service()
    reset_list_store()
    reset_note_store()
    reset_privacy_store()
    reset_display_store()
    reset_presence()
    reset_eufy_service()
    reset_voice_token_cache()
    reset_provider_override()
    reset_wake_provider_override()
    reset_invoke_gate_enabled_override()
    reset_relay_tickets()
    reset_local_tickets()
    reset_recognizer()
    reset_collection_store()
    retention.reset()
    yield
    get_settings.cache_clear()
    _build_provider.cache_clear()
    reset_timer_store()
    reset_todo_service()
    reset_list_store()
    reset_note_store()
    reset_privacy_store()
    reset_display_store()
    reset_presence()
    reset_eufy_service()
    reset_voice_token_cache()
    reset_provider_override()
    reset_wake_provider_override()
    reset_invoke_gate_enabled_override()
    reset_relay_tickets()
    reset_local_tickets()
    reset_recognizer()
    reset_collection_store()
    retention.reset()
