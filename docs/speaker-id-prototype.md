# Speaker ID prototype (log-only)

**Status:** prototype, off by default. Guesses which enrolled household member
spoke a voice turn — `travis`, `sarah`, or `unknown`. On the Azure relay path it
also tells the model who is speaking so "my" resolves to that person; elsewhere
it only logs.

## Why and what

Goal: let "what's **my** next event?" resolve to a person without the model ever
seeing audio. No conversational provider exposes speaker identity, so this is
local: an off-the-shelf ECAPA-TDNN speaker embedding (SpeechBrain, VoxCeleb)
compared against per-person enrolment centroids.

- `backend/app/voice/speaker_id.py` — WAV → 16 kHz → voiced frames → embedding
  → cosine vs centroids. `unknown` unless the best score ≥ `min_score` **and**
  beats the runner-up by `min_margin`. Short (< 1 s voiced) or quiet audio is
  `unknown` before embedding: on the XVF3800, far-field speech and TV embed
  alike, so a quality floor beats a guess.
- Logging: when `MISSION_CONTROL_SPEAKER_ID_ENABLED=true`, each stored voice debug
  capture gets a `speaker:` line in `voice-trace.log` and a `speaker` block in
  its `.json` sidecar. Fails open.
- Cost: ~40 ms per 2 s / ~100 ms per 5 s of audio on sartra-server's CPU.

## Evidence so far (2026-12-03 captures)

Two days of wake captures, unlabelled. A wake clip and its own following turn
score cosine ~0.56 median vs ~0.14 for random pairs. On 27 turns hand-labelled by
transcript (16 Travis, 4 a second speaker, 7 TV/audiobook), leave-one-out:
every known turn correct, TV either gated as too quiet or `unknown`, zero
cross-attributions. Over all 118 turns: 37 confident matches, 81 `unknown` (43
too quiet, 38 low score), no visible misattribution. **Small n and labels drawn
from context — not an accuracy claim.** The open risks are position/voice-effort
shift (couch and kitchen turns land near threshold) and quiet far-field speech.

2026-12-03 enrolment: 9 Travis turns (kitchen, at the kiosk, couch around the
corner) and 14 Sarah turns (sink, garage door, five more spots) — leave-one-out
23/23 correct, no unknowns, cross-person scores near zero.

## Resolving "my" (Azure relay)

The schedule digest in the prompt already tags every event with its owner, so
no tool changes are needed: the relay (`app/voice/relay.py`) buffers the turn's
input audio and, at the answer trigger, puts a system **Speaker note** between
the buffer commit and `response.create` — "the person speaking is Sarah (Sarah
Shapro's calendar)…", or "could not be identified… answer for the household".
Labels map to calendars by first name. The guess runs in a thread with a 0.5 s
budget (typically ~0.1 s; the model is warmed when the relay opens); past that
the answer goes out without a note. Trace: `speaker: live guess=…`.

Not covered: Gemini (browser-direct; the backend never sees turn audio) and
`provider` endpointing (the provider answers on its own, so there is no trigger
to slot the note before). Wake turns are always `hybrid`, so they are covered.

## Provisioning (per install, never committed)

```
pip install -e ".[speaker-id]"                 # onnxruntime
# in any env with torch + speechbrain (the WSL wake-training venv works):
python backend/scripts/export_speaker_model.py <ecapa checkpoint dir> backend/models/speaker/ecapa_voxceleb.onnx
```

Enrolment profiles (`backend/speaker-profiles.json`) are household voice data —
git-ignored, per install.

## Enrolment and acceptance testing

Every wake turn is already saved to `backend/voice-captures/` (the debug
capture). A scripted session labels itself by time window:

```
cd backend
python -m scripts.speaker_eval label labels.csv travis 20261204-190000 20261204-191000
python -m scripts.speaker_eval label labels.csv sarah  20261204-191500 20261204-192500
python -m scripts.speaker_eval eval labels.csv     # leave-one-out confusion at 3 thresholds
python -m scripts.speaker_eval enroll labels.csv   # writes speaker-profiles.json
```

Keep each window to one talker, and the TV off unless you are recording `other`.
Then set `MISSION_CONTROL_SPEAKER_ID_ENABLED=true`, restart, and check the live
`speaker:` lines against who actually spoke.

### Session script (each person, ~10 minutes)

**Enrolment (~12 turns).** Normal speaking voice, natural phrasing, spread
across positions — 3 turns each at the desk, couch, kitchen, and the room
behind:

- "Mission Control, what's on the calendar today?"
- "Mission Control, what do I have tomorrow afternoon?"
- "Mission Control, set a timer for four minutes." / "…stop the timer."
- "Mission Control, add coffee filters to the grocery list."
- "Mission Control, show me next week."

**Validation (separate window, ~12 turns, not used for enrolment)** —
designed to stress what enrolment didn't cover:

| Probe | Example | Exercises |
|---|---|---|
| Ownership phrasing (future target) | "What's my next event?", "Am I free Thursday at 3?", "When's my dentist appointment?" | The real use case; content varies, so it can't key on the phrase |
| Short command | "Stop the timer." / "Go home." | Expect `too_short` / `unknown` — correct behaviour, not a miss |
| Long request | "What does my week look like, and is anything on Saturday morning?" | Best case; should be confident |
| Position not enrolled | From the hallway or stairs | Generalisation across rooms |
| Raised / tired / quiet voice | Calling from the kitchen over the air fryer; a near-whisper late at night | Voice-effort shift (the main observed risk) |
| Background | Audiobook or TV playing at normal volume | Should drift to `unknown`, never to the other person |
| Back-to-back | Travis asks, Sarah asks immediately after | Each turn judged independently |
| Impostor | One person imitating the other; a guest or child, if available | `other` should come out `unknown` |

**What passes:** no Travis↔Sarah confusions at all (a misattribution is the
costly error); `unknown` is acceptable and expected for short, far, or noisy
turns. Target: most normal-distance ownership requests confidently correct.
