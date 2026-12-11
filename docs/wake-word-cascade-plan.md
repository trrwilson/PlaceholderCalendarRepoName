---
status: plan
summary: Multi-stage wake-word detection (candidate -> local verification -> cloud verification) to cut false accepts without losing correct accepts.
---

# Wake-word cascade — plan

Start here in a fresh session. Background, measurements and the current single-stage
setup are in `wake-word-provider-bakeoff.md` ("Retrain on the kiosk"), the training
environment in `wake-word-model-training-notes.md`, and the audio chain in
`audio-pipeline.md`.

## Why

One openWakeWord model with one threshold hits a floor. On 2026-12-02 at threshold
0.5, a video game on 5.1 speakers around a corner woke the kiosk ~40 times overnight
(quiet speech, peaks 0.04–0.07; two scored 0.90 / 0.98), while genuine attempts'
true peaks were 0.79–0.998. Raising the threshold to 0.8 trades a few correct accepts
for most — not all — false accepts. Production systems (Apple "Hey Siri" two-pass,
Amazon cloud-side wake verification) use a cascade instead: cheap and permissive
first, heavier and stricter only on candidates, user-facing experience only after
the last stage accepts.

## Current state (2026-12-02)

- Stage 1 exists: openWakeWord in the browser (`frontend/src/voice/wake/openWakeWord.ts`,
  feature pipeline matched to the reference), model retrained on the kiosk with real
  household negatives (`household-v1`, `tools/wake-training/runs/household-v1.txt`;
  installed as `frontend/public/models/wake/mission_control.onnx`, git-ignored).
  Held-out real clips at 0.6–0.7: recall 20/21, false accepts 1/20 (vs 2–3/20 for the
  previous model). Threshold 0.65 in `backend/.env`; per-display slider 0.4–0.9 in Settings → Voice.
- Stage 3 partly exists: a wake turn holds its reply (audio, tool calls, completion)
  until a final transcript carries a command, else drops silently after 2.5 s
  (`useVoiceSession.ts`, `REPLY_HOLD_GRACE_MS`).
- Observability: `backend/voice-trace.log` has `mic: wake-score` (per-second peak
  ≥ 0.3), `mic: wake-fired`, `mic: acquired/levels`. Voice captures
  (`backend/voice-captures/`, keep 60) hold each turn's audio incl. the pre-roll —
  the false wakes of 2026-12-02 00:03–03:13 and 08:17/08:37 are there.
- A fire's score is the first frame over threshold, not the peak (the detector
  suspends on fire). Get true peaks offline with the reference model
  (`C:\Users\trrwi\tools\wake-training\peaks.py`).

## Design

| Stage | Tuned for | Runs | UX |
| --- | --- | --- | --- |
| 1 candidate | recall; tens of FAs/min OK | browser openWakeWord, low threshold (~0.3–0.4) | none |
| 2 local verify | balanced; a few FAs/hour | backend, ~2 s around the candidate: (a) openWakeWord **custom verifier** trained on household clips; (b) local faster-whisper + fuzzy phonetic match on "mission control" | tentative cue (faint) |
| 3 cloud verify | precision | the voice session itself: reply/tools/full UI only once the cloud transcript shows a command (optionally a fuzzy wake-phrase match) | full "Listening" + reply |

- **2a custom verifier:** openWakeWord's `custom_verifier_models` — a logistic
  regression on its embeddings, trained from a few dozen real positives (household
  "Mission Control") and negatives (game audio, the assistant's own voice, room
  noise). Cheapest, most targeted cut.
- **2b phonetic check:** `faster-whisper` is already a backend dependency (local
  voice path, `app/voice/local/`). Fuzzy-match tolerant of the observed mishearings
  ("edition/position/ignition/magician control"). Independent of the oWW embedding.
- Combine 2a + 2b (both, or a weighted score).
- **Latency:** start token + session connect speculatively at stage 1 (discard on
  reject); at stage-2 accept stream pre-roll + live audio and show the tentative cue;
  full UX at stage-3 accept, normally within the first second of the command.
- Stage 2 is a new backend endpoint (LAN-gated; diagnostics-style, not privacy-locked)
  taking the candidate audio; keep it a small typed addition per `backend/AGENTS.md`.

## Steps

1. **Candidate logging + capture, no behaviour change.** Report stage-1 candidates at
   a low threshold (score, time) to the trace and save ~2.5 s of their audio (move the
   temporary capture from the retired Azure relay — `MISSION_CONTROL_WAKE_MISS_CAPTURE_*`,
   `app/voice/wake_azure.py` `BurstTracker` — to stage-1 candidates). Room audio on
   disk: time-bounded, git-ignored, delete after. *Done:* `wake: candidate` trace
   lines + `MISSION_CONTROL_WAKE_CANDIDATE_*` (`app/voice/wake_candidates.py`,
   `audio-pipeline.md`).
   *Exploratory add-on:* `MISSION_CONTROL_WAKE_XVF_TELEMETRY=true` (`.[xvf]` extra)
   polls the XVF3800 over USB control (~9 Hz, alongside the browser's stream) and
   appends a per-clip summary (`xvf={...}`: speaker DoA + spread, auto-beam DoA +
   spread, speech-flag fraction, per-beam speech energy and fixed-beam dominance,
   AGC gain, AEC convergence) to each candidate line, plus a JSON sidecar beside any
   captured clip (`app/voice/xvf_telemetry.py`). Per-beam detail was added the same
   evening: each focused beam's direction, spread and share of speech energy,
   the free-running beam's spread, `auto_hops` (jumps over 20° between polls in the
   auto-select beam — the one the kiosk listens on), and `auto_on_free_frac` (time
   it spent following the twitchy free-running beam). The sidecar also carries the
   raw per-poll `samples`, timed in ms before the candidate, for checking alignment
   against the clip's audio. Log only — to judge whether direction
   adds anything to the score before it is a feature of 2a / an aggregate threshold.
2. **Label + train 2a.** Semi-automatic labels with local Whisper (as in
   `tools\wake-training\real_labels.csv`), hand-check the borderline ones; train the
   verifier in the WSL env (`/root/wakeword`).
3. **Shadow mode.** Run 2a (+ 2b) on every candidate and log the decision alongside
   what the single threshold did — for a day or two — before it gates anything.
4. **Per-stage curves.** Recall vs FA for each stage from the labelled corpus; pick
   operating points.
5. **Gate on it:** stage 1 low threshold, stage-2 accept opens the turn with the
   tentative cue, stage-3 (extend the reply hold) commits. Update `docs/voice-commands.md`,
   `docs/audio-pipeline.md` and the bake-off doc.

## Capture for retraining: linkage, labels, retention

Written while `MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_ENABLED` and collection is not
paused from the Debug tab (`app/voice/collection.py`), never while privacy mode is on (`app/voice/wake_candidates.py`, `app/voice/wake_labels.py`).

- **Linkage.** The kiosk mints a 12-hex candidate id per episode
  (`openWakeWord.ts`). It is in the clip name
  (`<stamp>-<score>-<fired|cand>-<id>.wav`), on the fire's verdict request, and in the
  turn's debug capture sidecar (`wake_candidate_id`), so a clip joins its session directly.
- **Sidecar** (JSON beside the WAV): `xvf` / `samples` as before; `scores` (the
  episode's per-frame scores); `gate` (`decision`, `reasons`, `speaking`);
  `provenance` (model file + 12-char SHA-256, provider, threshold, candidate
  threshold, gate version/config, the AGC gain the telemetry read, local + UTC time);
  `label`. The XVF beam mode is not read back, so it is not stamped.
- **Labels** (`label.auto`, set when the linked turn's capture lands; `label.human`
  from the kiosk):
  - `likely_false`: the wake turn was abandoned with no command, had an empty
    transcript, or was stopped ("never mind", or Stop on a still-empty turn) before
    or within 2 s of the reply's first audio.
  - `likely_true`: outcome `ok` and at least two words besides the wake phrase.
  - `probable_miss`: a clip that did not open a turn (below threshold, or
    gate-rejected), followed within 10 s by push-to-talk or a `likely_true` wake.
  - `unknown`: anything else. A gate reject starts as `unknown` with signal `gate-reject`.
  - `human: false_wake`: the wake turn was stopped ("never mind", or Stop with no
    content) within 5 s of opening (`POST /api/voice/wake/label`, LAN + privacy gated).
    A deliberate "Mission Control, never mind" is labelled too — check before training.
- **Retention** is a byte budget per store (`…_CAPTURE_MAX_GB`, 20 GB each) with
  least-valuable-first eviction down to 95% of it; only human-labelled clips (and
  the turns they opened) are never evicted. Order and rationale:
  `app/voice/retention.py`. Earlier this protected every `fired`, `probable_miss`
  and `likely_false` clip, which left the directory unbounded.
- **Triage**: from `backend/`, `python -m scripts.wake_triage --wake-dir wake-captures
  --session-dir voice-captures --out wake-triage.csv`. One row per clip (gate, labels,
  linked transcript/outcome, DOA, model hash), high-score `likely_false` first, then
  `probable_miss`, then conflicting labels. Read-only; old clips load with empty columns.
- **Backfill** (clips from before candidate ids): `python -m scripts.wake_backfill
  --wake-dir wake-captures --session-dir voice-captures --trace voice-trace.log` writes
  a JSON report of what it would change; `--apply` edits sidecars only (never WAVs,
  never deletes), and a second run is a no-op. It links each `fired` clip to the
  earliest unused `via_wake` session 0–8 s later (local clip name vs UTC
  `started_at`), stored as `backfill.session_file`, which triage joins on. It recovers
  `gate` from `wake: verdict` trace lines and provider + threshold from
  `wake: candidate` lines (each within 2 s, matching score), and labels with the same
  `auto_label()` rules, marked `"source": "backfill"`. The model hash is stamped only
  when the model file predates the clip. Candidate threshold, gate config and
  per-frame score curves are not recoverable.

## Interim gate (2026-12-02, live)

A stop-gap ahead of steps 2–5, after an audiobook in the next room caused ~6 false
wakes an hour at threshold 0.65. Five of them reached a spoken reply (14:18, 15:22,
16:46, 17:00, 17:37), one turned privacy mode on, and two set off a self-trigger
chain (the kiosk's reply re-woke it).

**What leaked and why.** The reply hold (stage 3, partial) dropped most false wakes,
but the cloud transcriber kept handing it "commands" for narration ("Good job.",
"Dark Side.", a Welsh "thanks for watching" hallucination). The model then acted on
them. The XVF3800 never reports AEC convergence here, so the kiosk's own reply
sounds like a loud, near talker from the speakers' side (319–342°).

**What the telemetry showed** (88 candidates, 9 real attempts, 24 fired negatives;
labels from transcripts + local Whisper):

| Signal | Real | Fired audiobook | Use |
|---|---|---|---|
| Wake score | 0.83–1.00 | 0.65–0.97 | none: overlaps |
| AGC gain, min over the clip | 4.1–9.2 | 12.1–32 | primary (thin gap — room loudness moves it) |
| Peak beam speech energy | 2.5–13.1M | 0.1–4.8M | floor only |
| Speaker direction | front / couch / left | 60–135°, 196° — *also in front* | speaker sector only; no "in front" boost |

A direction reading of exactly ~108° with ~0 spread is the fixed beam's resting
value, not a measurement — treat it as missing.

**The gate** (`backend/app/voice/wake_gate.py`, `POST /api/voice/wake/verdict`,
`MISSION_CONTROL_WAKE_GATE_*`; frontend `useVoiceSession.ts` `handleWake`):

1. `reject` if the kiosk is speaking **and** the usable direction is in the speaker
   sector (300–360°) — the self-trigger guard. Applied at all times at first, it
   rejected three real attempts within minutes (18:42–18:43): a person close to the
   screen reads 328–346°, the same as the speakers, so it now applies only during
   playback, the only time a self-trigger can happen. A barge-in fire silences the reply *before* asking, so the
   kiosk's own audio is limited to the pre-roll, and is then judged like any other
   fire (`kiosk_speaking` is traced only). Whether direction alone is enough
   against self-triggers is under live test; a blanket reject while speaking was
   tried and reverted the same evening because barge-in matters more.
2. `accept` if AGC min ≤ 11 **and** peak speech energy ≥ 2M.
3. otherwise `hold`: the turn opens, and the reply is released only if the
   transcript opens with "…control" within its first few words
   (`hasKeywordLead`) — a rescue for a quiet or distant real speaker.

On today's data it accepts all 9 real attempts and stops every leak and
self-trigger. A real attempt the transcriber mangles ("Thank you for your time")
passes only through `accept`. It fails open (`accept`) when off, without
telemetry, or when the request fails or takes over 400 ms. Each decision is one
`wake: verdict` trace line with its features. Candidate logging and capture are
unchanged, so false rejects can be found in the same data. **Retune or retire it**
once step 4's curves exist; it is fitted to one afternoon and one interfering source.

## Open questions

- Tentative-cue design (frontend/AGENTS.md: event legibility, no chrome noise).
- Whether stage 2 needs a GPU at all (expect CPU int8 to be enough for 2 s windows).
- Retraining the stage-1 model with game audio as hard negatives — complementary.
