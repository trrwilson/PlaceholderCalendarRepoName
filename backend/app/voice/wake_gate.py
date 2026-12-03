"""Wake gate: a crude accept / hold / reject verdict on each wake fire.

A stop-gap against the audiobook false wakes of 2026-12-02
(docs/wake-word-cascade-plan.md → "Interim gate"). When the kiosk's detector
fires it asks ``POST /api/voice/wake/verdict`` before opening a turn; the
answer comes from the XVF3800 telemetry already buffered for the clip
(``app/voice/xvf_telemetry.py``):

- ``reject`` — the kiosk was speaking and the sound came from its speakers'
  direction (its own reply re-triggering it). Only while speaking: a person
  standing close to the screen reads from that same direction, and three real
  attempts were rejected when this applied at all times (2026-12-02). The kiosk
  silences its reply the moment the detector fires, before asking, so its own
  audio is limited to the pre-roll.
- ``accept`` — the array's AGC came down (a near, deliberate talker) and the
  beams heard enough speech energy.
- ``hold`` — otherwise: the turn opens, but its reply is released only if the
  transcript starts with something like "…control" (a quiet or distant real
  speaker can still get through; a narrator almost never says it).

Fails open (``accept``) when the gate is off or no telemetry is available.
Every verdict is one ``wake: verdict`` trace line with the features it used.
"""

from __future__ import annotations

import json
import math
from typing import Any, Literal

from app.config import Settings
from app.voice.trace import note

Decision = Literal["accept", "hold", "reject"]

_CLIP_SECONDS = 2.5  # the frontend's CANDIDATE_CLIP_SECONDS
_MAX_DIRECTION_SPREAD = 30.0
# Bump when the rules in ``decide`` change, so captured clips record which gate judged them.
GATE_VERSION = "2026-12-02b"


def gate_config(settings: Settings) -> str:
    """The gate's version and live settings, stamped on every captured wake clip."""
    if not settings.wake_gate_enabled:
        return f"{GATE_VERSION} off"
    return (
        f"{GATE_VERSION} agc_max={settings.wake_gate_agc_max:g} "
        f"energy_min={settings.wake_gate_energy_min:g} "
        f"speaker={settings.wake_gate_speaker_sector_start:g}-"
        f"{settings.wake_gate_speaker_sector_end:g}"
    )


def usable_direction(xvf: dict[str, Any]) -> float | None:
    """The speaker direction when it is a real measurement: not missing, not
    wandering, and not the fixed beam's resting ~108° with no spread."""
    doa = xvf.get("speaker_doa_deg")
    spread = abs(xvf.get("speaker_doa_spread_deg", math.inf))
    if doa is None or spread > _MAX_DIRECTION_SPREAD:
        return None
    if 106 <= doa <= 109 and spread < 1:
        return None
    return float(doa)


def in_sector(deg: float, start: float, end: float) -> bool:
    """Is ``deg`` inside the clockwise arc ``start``→``end`` (wraps past 360)?"""
    deg, start, end = deg % 360, start % 360, end % 360
    return start <= deg <= end if start <= end else deg >= start or deg <= end


def decide(
    settings: Settings, xvf: dict[str, Any] | None, *, kiosk_speaking: bool
) -> tuple[Decision, list[str]]:
    if not settings.wake_gate_enabled:
        return "accept", ["gate-off"]
    if not xvf or not xvf.get("n"):
        return "accept", ["no-telemetry"]
    doa = usable_direction(xvf)
    if (
        kiosk_speaking
        and doa is not None
        and in_sector(
            doa, settings.wake_gate_speaker_sector_start, settings.wake_gate_speaker_sector_end
        )
    ):
        return "reject", [f"speaker-sector:{round(doa)}"]
    reasons = []
    if xvf.get("agc_gain_min", math.inf) > settings.wake_gate_agc_max:
        reasons.append(f"agc:{xvf.get('agc_gain_min')}")
    if xvf.get("energy_max", 0.0) < settings.wake_gate_energy_min:
        reasons.append(f"energy:{xvf.get('energy_max')}")
    return ("hold", reasons) if reasons else ("accept", ["near-speech"])


def wake_verdict(
    settings: Settings,
    *,
    provider: str,
    score: float,
    kiosk_speaking: bool,
    candidate_id: str | None = None,
) -> tuple[Decision, list[str]]:
    """Decide on one wake fire and trace the decision with its features (and,
    when the kiosk named the candidate, store it in that clip's sidecar)."""
    xvf = None
    if settings.wake_gate_enabled and settings.wake_xvf_telemetry:
        from app.voice.xvf_telemetry import candidate_telemetry

        xvf = candidate_telemetry(_CLIP_SECONDS)
    decision, reasons = decide(settings, xvf, kiosk_speaking=kiosk_speaking)
    features = f" xvf={json.dumps(xvf, separators=(',', ':'))}" if xvf else ""
    note(
        f"wake: verdict decision={decision} reasons={','.join(reasons)} "
        f"provider={provider} score={score:.3f} speaking={'yes' if kiosk_speaking else 'no'}"
        f"{features}"
    )
    if candidate_id:
        from app.voice.wake_candidates import attach_verdict

        attach_verdict(settings, candidate_id, decision, reasons, kiosk_speaking)
    return decision, reasons
