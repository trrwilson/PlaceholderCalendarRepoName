import { useCallback, useEffect, useRef, useState } from 'react'

import { AudioSink, MicCapture, micSource } from './audio'
import { voiceDebugRecorder } from './debugRecorder'
import { MainThreadLagProbe, VoiceTimeline, prewarmVoice, recordVoiceTurn } from './instrument'
import {
  type ConversationalVoiceProvider,
  type EndpointingMode,
  type VoiceEvent,
  VoiceSessionError,
  VoiceUnavailableError,
  createVoiceProvider,
} from './providers'
import { postFalseWake, postVoiceDiagnostic, requestWakeVerdict } from './diagnostics'
import { isStopCommand } from './stopCommand'
import { dispatchToolCall } from './tools'
import { TurnAudio } from './turnAudio'
import type {
  DashboardActions,
  VoiceError,
  VoiceErrorKind,
  VoiceStatus,
  VoiceTranscript,
} from './types'
import { readBargeInPref, writeBargeInPref } from './wake/bargeIn'
import type { WakeEvent } from './wake/detector'
import { lastVoicedAfter, prerollProfile, roomFloorBefore } from './wake/prerollLevels'
import { useWakeWord } from './wake/useWakeWord'

const MAX_CONSECUTIVE_FAILURES = 3
/** How long to wait for the model to make *any* progress before giving up.
 * Re-armed on every sign of life — transcript, tool call, or audio — so a turn
 * that is merely slow keeps its budget instead of spending it once. A healthy
 * turn produces an input transcript within a second of the stream ending; 12 s
 * with nothing at all means the session has genuinely stalled. */
const RESPONSE_TIMEOUT_MS = 12_000

/**
 * Audible "I'm listening" cue when a turn opens. On by default (placeholder tone
 * for now); silence it with `localStorage['voice.cue'] = 'off'`.
 *
 * The cue plays through the echo-cancelled output (see `AudioSink`), so it no
 * longer needs to be kept out of the capture by deafening the level detector.
 */
function playListeningCue(sink: AudioSink | null): void {
  let on = true
  try {
    on = localStorage.getItem('voice.cue') !== 'off'
  } catch {
    // localStorage unavailable — default to playing the cue.
  }
  if (on) sink?.playTestTone()
}

// End-of-speech detection is negotiated per provider (`session.endpointing`; see
// EndpointingMode and docs/voice-provider-bakeoff-plan.md -> "End-of-speech
// ownership"):
//
//   client   — no provider VAD; the mic-level check below is the whole
//              endpointer, with `SILENCE_HOLD_MS` after speech ends the turn.
//              The kiosk brackets the turn (startActivity + endActivity).
//   hybrid   — the provider VAD emits `speech-stopped`, which is the primary
//              end-of-turn signal; the mic-level check is a longer-hold backstop
//              (`SERVER_VAD_BACKSTOP_MS`) for when it doesn't arrive. endActivity
//              still fires to finalise.
//   provider — the provider owns end-of-speech and the reply; the mic-level
//              check does NOT endpoint (only `MAX_LISTEN_MS` and the Stop tap
//              do), and endActivity is a no-op.
//
// The backstop judges "are they still talking?" *relative to how loud this
// speaker's speech has actually been*. An absolute floor cuts the quiet tail of
// a normal sentence ("...for five minutes" trails ~15 dB under the stressed head)
// off mid-word — see docs/voice-support-plan.md, tenth run.
//
// Every RMS below is stated at `LEVEL_REFERENCE_GAIN_DB` (gain.ts), and
// `MicCapture` normalises the level it reports to that reference. So these are
// properties of the room and the microphone, and re-tuning
// `MISSION_CONTROL_MIC_INPUT_GAIN_DB` for a quiet mic does not silently move the
// speech gate with it. Re-measure them only against a capture recorded at the
// reference gain. Levels are high-passed (`levelFilter.ts`); speech reads ~0.8× its
// full-band RMS, so the absolute speech gates below were scaled to match.
/** RMS that arms "someone is speaking" the first time. Absolute — room noise
 * must not open a turn. */
const SPEECH_RMS = 0.008
/** Once armed, a frame still counts as speech at this fraction of the turn's
 * running speech level... */
const SPEECH_LEVEL_FRACTION = 0.12
/** ...but never below this absolute floor. */
const SPEECH_RMS_FLOOR = 0.004
/** The speech-level estimate is clamped here, so a cough or a clipped sample
 * can't lift the relative gate out of reach of a normal voice. */
const SPEECH_LEVEL_CEILING = 0.25
/** Silence this long after speech ends the turn when the mic-level check is the
 * only endpointer. Dead time on every such turn, so kept just long enough to
 * ride out a mid-sentence pause. */
const SILENCE_HOLD_MS = 700
/** `SPEECH_RMS_FLOOR` assumes the room goes quieter than a voice between
 * phrases. The kiosk's former VB-CABLE feed from the Invoke far-field mic did not — its
 * noise floor sat around 0.015–0.02 RMS, above both the absolute floor and
 * `speechLevel * SPEECH_LEVEL_FRACTION`. So once speech had been heard the
 * "still talking?" gate never dropped back under the incoming level, `lastVoiceAt`
 * was refreshed on every frame, and the turn only ever ended at `MAX_LISTEN_MS`
 * (the reported "unfinalized for up to 15 s", worst on the VB-CABLE input).
 *
 * The fix mirrors the wake content gate (`WAKE_CONTENT_FLOOR_MULT`): sample the
 * room's own noise floor from the quiet *before* the user starts speaking and
 * lift the endpointer's floor to a small multiple of it. Sampled pre-speech
 * only, never off a sentence's quiet tail, so a clean mic — or a turn with no
 * leading silence — behaves exactly as before. */
const NOISE_FLOOR_MULT = 1.8
/** Ceiling on the sampled-floor gate: past this a room is loud enough that the
 * mic cannot separate speech from it and nothing here helps, so don't let the
 * endpoint floor climb into the range of a normal speaking level. */
const NOISE_FLOOR_CEILING = 0.03
/** Only frames quieter than this seed the noise-floor estimate. Above it a frame
 * is plausibly speech (or a transient), not room tone — seeding off it would
 * push the endpoint gate up into the command itself. Set between a far-field
 * feed's resting floor (~0.01–0.02, see `WAKE_CONTENT_RMS`) and a speaking
 * level, so the continuous VB-CABLE floor is captured but an eager talker's
 * first word is not.
 *
 * Raised from 0.02 (2026-09): mild-but-real background noise (a fan, distant
 * TV) routinely sits right around the old ceiling, so it was never sampled —
 * `noiseFloorRef` stayed unset, `endpointFloor` fell back to the much lower
 * `SPEECH_RMS_FLOOR`, and that noise then permanently read as "still
 * talking", stalling the turn out to the backstop or `MAX_LISTEN_MS`. This
 * still sits well under a speaking level. */
const NOISE_FLOOR_SAMPLE_CEILING = 0.028
/** A loud but *steady* room — a filling tub's pipe, a dishwasher, a dryer's hum —
 *  sits above both `NOISE_FLOOR_SAMPLE_CEILING` and `NOISE_FLOOR_CEILING`, so the
 *  floor above was never sampled (or was capped under the noise) and every frame
 *  read as "still talking" until `MAX_LISTEN_MS` (2026-12-02: a ceiling pipe at
 *  ~0.031 RMS, three wake turns all ran the full 15 s). Frames whose level holds
 *  within this max/min ratio over `STEADY_NOISE_FRAMES` are trusted as room noise
 *  at any level — a voice never holds that still. */
const STEADY_NOISE_RATIO = 1.35
const STEADY_NOISE_FRAMES = 6
/** ...but never above this: past it a "steady" stretch is more likely a held
 *  vowel than a room (speech on the array runs 0.05–0.2; that pipe ~0.031, a
 *  dishwasher ~0.02 — docs/audio-pipeline.md). */
const STEADY_NOISE_MAX = 0.045
/** End-of-speech gate over a steady loud floor. Much tighter than
 *  `NOISE_FLOOR_MULT`: speech over that pipe peaked only 4–6 dB above it, so 1.8×
 *  would have read the speech itself as silence; the steadiness that qualified
 *  the floor (±~10%) is what makes a small margin safe. */
const STEADY_NOISE_MULT = 1.25
/** Consecutive ~100 ms frames clearing `voiceGate` required before a frame
 * counts as renewed speech and resets the silence-hold clock. A bursty,
 * non-steady noise source (a running clothes dryer's tumble, not a flat fan
 * hum) routinely pokes one isolated frame over an otherwise-correct gate;
 * treating that single frame as "still talking" reset `lastVoiceAt` on every
 * such poke and the 700 ms hold never elapsed, so the turn rode out to
 * `MAX_LISTEN_MS` even for a one-second command (confirmed against captured
 * turns: 15 s+ with a room noise floor of ~0.01-0.02 RMS throughout). Requiring
 * a short run filters an isolated burst while still catching genuinely
 * resumed speech within ~200 ms. */
const SILENCE_RESET_FRAMES = 2
/** Silence hold when the provider VAD owns the endpoint (`endpointing: hybrid`,
 * or after a `speech-started` on any provider): trust it to send `speech-stopped`
 * and only step in as a backstop if it doesn't.
 *
 * Lowered from 2_500 (2026-09): reported endpointing as "very slow" traced to
 * this backstop routinely being the thing that actually ends the turn (the
 * provider's own `speech-stopped` not firing promptly, especially with mild
 * background noise) — so its value was already dictating perceived latency on
 * a lot of turns, not just a rare fallback. Still well above `SILENCE_HOLD_MS`
 * (700) so a genuine provider-VAD miss doesn't collide with a normal
 * mid-sentence pause. */
const SERVER_VAD_BACKSTOP_MS = 1_200
/** Never auto-end before this, so a slow start isn't cut off. */
const MIN_LISTEN_MS = 600
/** Hard cap on a single listening turn. */
const MAX_LISTEN_MS = 15_000
/** Give up on a turn where no speech was ever heard. Ending at MAX_LISTEN_MS
 * made someone who tapped by accident stare at "Listening…" for 15 s. */
const NO_SPEECH_TIMEOUT_MS = 5_000
/** After the model says it has finished generating, how long the audio sink may
 * take to play out before we stop waiting. Generous: the whole point is that the
 * reply is already buffered and should be allowed to finish. */
const PLAYOUT_GRACE_MS = 20_000
/** End reasons that mean "we decided on our own that nothing was said". Only
 * these abandon the turn; an explicit tap always submits what we captured. */
const AUTO_ABANDON_REASONS = new Set(['no-speech', 'max-listen-silent'])
/** A tap-to-talk turn abandoned for no speech whose loudest frame over the
 * whole turn stayed under this (at `LEVEL_REFERENCE_GAIN_DB`, ~-54 dBFS) was
 * not a person staying quiet — even a silent room reads above it on a working
 * mic. It is a muted, unplugged, wrong, or badly under-gained input, so say so
 * rather than ending quietly and leaving them to guess. */
const MIC_DEAD_RMS = 0.0012
export const MIC_TOO_QUIET_MESSAGE =
  "The microphone is barely picking up any sound. Check that the right input device is selected and that it isn't muted or turned down."
/** The mic's echo canceller (browser AEC over the loopback playout) takes a beat
 * to converge on turn start. For this long, don't trust the level enough to arm
 * `spoke` or grow the speech-level estimate — but do keep the silence clock
 * fresh (treat the window as "voice active") so the hold isn't already spent
 * when the window lifts. */
const AEC_SETTLE_MS = 250
/** A wake turn tolerates a wide gap between "Mission Control" and the command
 * (staged activation: keyword … wait for the ack … speak). Until *content*
 * speech is heard on the live mic the turn is not end-of-speech- or
 * answer-eligible; this is the ceiling on that wait before the turn is abandoned
 * silently. Well under `MAX_LISTEN_MS`, and short enough that a false wake on the
 * basic keyword tier only briefly opens the mic to the cloud.
 * See docs/voice-activation-ux-mvp.md. */
const WAKE_CONTENT_TIMEOUT_MS = 3_500
/** Wake turn content gate — the minimum live-mic RMS that can mean the *command*
 * has started, as distinct from the keyword tail, a cough, or the mic's own
 * floor. The real bar is relative (`WAKE_CONTENT_FLOOR_MULT` × the sampled room
 * floor), so a noisy room still needs ~0.03–0.05; this absolute minimum only
 * matters in a quiet room. It was 0.03 (sized for the Invoke's noisy far-field
 * feed) and on the XVF3800 it rejected a talker around a corner at ~0.015–0.035
 * RMS — 10–20× a 0.0016 floor — abandoning real turns (2026-12-03 couch /
 * closet captures). */
const WAKE_CONTENT_RMS = 0.01
/** …and the bar is also at least this multiple of the room floor sampled over
 * the opening window, so a loud room can't open the gate on its own noise. The
 * sampled floor is clamped to [`SPEECH_RMS_FLOOR`, `WAKE_FLOOR_CEILING`] first
 * (no sample at all falls back to `SPEECH_RMS`). */
const WAKE_CONTENT_FLOOR_MULT = 2.5
const WAKE_FLOOR_CEILING = 0.02
/** Consecutive ~100 ms mic frames that must clear the bar before the gate opens.
 * A door slam or one hot frame is one frame; a spoken word is several. */
const WAKE_CONTENT_FRAMES = 3
/** How long after the pre-roll handoff to keep sampling the room floor. Longer
 * than `AEC_SETTLE_MS` so a keyword tail bleeding into the first frames does not
 * dominate the estimate (the sample is a per-frame minimum). */
const WAKE_FLOOR_WINDOW_MS = 600
/** Voice Live's `silence_duration_ms` (backend `relay.py`,
 * `voice_live_turn_detection`). A `speech-stopped` offset (`audio_end_ms`) is
 * stamped after this trailing silence, so the speech itself ended this much
 * earlier. Keep the two in step. */
const PROVIDER_VAD_SILENCE_MS = 500
/** Wake turn: a provider `speech-stopped` whose speech ended at least this far
 * past the keyword's end carried a command, not only the keyword. The keyword's
 * end is estimated from the wake fire, which already lags the spoken word, so
 * the estimate errs late (towards ignoring a stop) and the margin stays small. */
const KEYWORD_STOP_MARGIN_MS = 250
/** Wake turn: a provider stop whose speech ran at least this far past the
 *  keyword proves the command by itself — the turn ends on the stop, without
 *  waiting ~0.4–0.6 s more for a transcript. The mic-level gate cannot stand in:
 *  on the far-field array speech sits only 2–3× above the room, under the
 *  content bar. "What's coming up?" measured ~380 ms past the estimate. Safe to
 *  act on early: the reply stays held until a transcript carries a command. */
const VAD_CONTENT_MIN_MS = 300

const round4 = (value: number) => Math.round(value * 10_000) / 10_000
/** Token requests for a wake turn carry this surface so the backend clamps the
 * grant to `hybrid` endpointing — the client must own the answer trigger to
 * withhold it for an empty turn. */
const WAKE_SURFACE = 'kiosk-wake'
/** A wake turn stopped ("never mind", or a Stop tap before any content) within
 *  this long of opening is reported as a false wake on its captured clip
 *  (`POST /api/voice/wake/label`) — training data only, no behaviour change. */
const FALSE_WAKE_WINDOW_MS = 5_000
/** Wake turn only: the reply (audio, tool calls, completion) is held until a
 *  final user transcript with a real command arrives. If the model finishes and
 *  none has come within this long, the turn is dropped silently — a false wake on
 *  background speech (a game, the TV) must not get an answer (2026-12-02). */
const REPLY_HOLD_GRACE_MS = 2_500
/** Provider events held back while a wake turn's reply is on hold. */
const HELD_EVENTS = new Set(['audio', 'tool-call', 'assistant-transcript', 'generation-complete', 'turn-complete', 'closing'])
const COMPLETION_EVENTS = new Set(['generation-complete', 'turn-complete', 'closing'])
/** Leading vocative on a wake turn — "hey/ok Mission Control," — stripped before
 * the "is there a real command here?" checks (the pre-roll still carries the
 * keyword audio; the prompt has a matching belt line). */
const WAKE_PHRASE_RE = /^\s*(?:hey\s+|ok\s+|okay\s+)?mission[\s-]*control[\s,.!?]*/i

function withoutWakePhrase(text: string): string {
  return text.replace(WAKE_PHRASE_RE, '').trim()
}

/** A `hold` verdict from the interim wake gate releases the reply only if the
 *  transcript opens with something like "…control" within its first few words —
 *  the transcriber renders the keyword loosely ("condition control", "You should
 *  control …"), while audiobook narration that slipped past the detector almost
 *  never says it (docs/wake-word-cascade-plan.md → "Interim gate"). */
const KEYWORD_LEAD_RE = /^\W*(?:[\w']+\W+){0,3}?[\w']*control/i

export function hasKeywordLead(text: string): boolean {
  return KEYWORD_LEAD_RE.test(text)
}

const FALLBACK_MESSAGE: Record<VoiceErrorKind, string> = {
  disabled: 'Voice support is turned off.',
  network: 'Could not reach the voice service.',
  microphone: 'The microphone could not be started.',
  session: 'The voice connection failed.',
  unknown: 'Voice input hit an unexpected problem.',
}

function microphoneError(cause: unknown): VoiceSessionError {
  const name = (cause as { name?: string })?.name
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return new VoiceSessionError('microphone', 'Microphone access is blocked for this display.')
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') {
    return new VoiceSessionError('microphone', 'No microphone was found.')
  }
  if (name === 'NotReadableError' || name === 'AbortError') {
    return new VoiceSessionError('microphone', 'The microphone is already in use.')
  }
  return new VoiceSessionError('microphone', FALLBACK_MESSAGE.microphone)
}

interface Options {
  apiBaseUrl: string
  actions: DashboardActions
  surface?: string | null
  /** Privacy mode is on — the session stays up but every tool call except the
   *  unlock keypad is refused (docs/privacy-mode-plan.md, resolution 5). */
  privacyLocked?: boolean
  /** A full-screen dialog (e.g. the notes PTT modal) owns speech input right
   *  now: the wake-word detector is suspended exactly as it is mid-turn, the
   *  Ask button / a wake detection cannot open a new turn, and any turn
   *  already in flight when this flips true is torn down. Set by
   *  `VoiceSuppressionProvider` — see `frontend/src/voice/suppression.ts`. */
  suppressed?: boolean
  /** "Mission Control, stop" was heard. Lets the app silence what the person is
   *  most likely telling to stop — a ringing timer — beyond the turn itself.
   *  Returns true when it did silence something. */
  onStopCommand?: () => boolean
}

/**
 * Tap-to-talk voice control. `startTurn()` mints a constrained ephemeral token,
 * opens a Gemini Live session, and streams the microphone; `stopTurn()` ends the
 * user's turn. One session per turn — simple and robust against session limits.
 *
 * Failures are classified (`VoiceError.kind`) so the UI can explain what broke
 * and offer a retry. After `MAX_CONSECUTIVE_FAILURES` in a row, or a hard
 * `disabled` result from the backend, `status` becomes `unavailable`; a
 * `disabled` result stays that way until reload, other kinds allow another
 * `startTurn()`.
 *
 * The wake-word front end (`useWakeWord`, wired in below) is exactly that: on a
 * local "Mission Control" detection it calls the same `startTurn()` the Ask
 * button does, flushing the buffered pre-roll audio into the session so the
 * start of the command is not lost. End-of-speech follows `session.endpointing`
 * exactly as it does for a tap (see the constants block below). Push-to-talk
 * stays independent of all of it.
 */
export function useVoiceSession({
  apiBaseUrl,
  actions,
  surface = null,
  privacyLocked = false,
  suppressed = false,
  onStopCommand,
}: Options) {
  const [status, setStatus] = useState<VoiceStatus>('idle')
  const [transcript, setTranscript] = useState<VoiceTranscript>({ user: '', assistant: '' })
  const [error, setError] = useState<VoiceError | null>(null)
  const [micActive, setMicActive] = useState(false)
  // Experimental wake barge-in (`wake/bargeIn.ts`): while a reply is playing the
  // detector stays live, and a detection cuts the reply for a new turn.
  const [bargeIn, setBargeInState] = useState(readBargeInPref)
  const bargeInRef = useRef(bargeIn)
  bargeInRef.current = bargeIn
  // Latest transcript, for the debug recorder to file alongside the audio it kept.
  const transcriptRef = useRef(transcript)
  transcriptRef.current = transcript

  const sessionRef = useRef<ConversationalVoiceProvider | null>(null)
  const micRef = useRef<MicCapture | null>(null)
  const sinkRef = useRef<AudioSink | null>(null)
  const failuresRef = useRef(0)
  const turnCompleteRef = useRef(false)
  const sinkBusyRef = useRef(false)
  const timelineRef = useRef<VoiceTimeline | null>(null)
  // Runs for the whole turn so the timeline can say whether slow response
  // audio was the server generating slowly or this thread being too busy to
  // drain the socket (which throttles the sender via TCP backpressure).
  const lagRef = useRef<MainThreadLagProbe | null>(null)
  // The provider assembles the user transcript and every `user-transcript` event
  // now carries the FULL best-so-far string (not a fragment) — so a late
  // correction from the recogniser replaces the early, often wrong, guess
  // instead of leaving it stranded on screen through the model's thinking time.
  // `final` is the settled text; `interim` is a low-latency preview shown only
  // until settled text starts arriving.
  const finalUserRef = useRef('')
  // This turn's outgoing audio, for a tool that needs a second transcription
  // pass (`add_note`). Reset when the next turn starts streaming.
  const turnAudioRef = useRef(new TurnAudio())
  const interimUserRef = useRef('')
  // Client-side end-of-speech state (see constants above).
  const spokeRef = useRef(false)
  const lastVoiceAtRef = useRef(0)
  const listenStartRef = useRef(0)
  const levelLoggedAtRef = useRef(0)
  const peakRmsRef = useRef(0)
  /** Loudest mic frame over the whole turn (`peakRmsRef` resets every log). */
  const turnPeakRmsRef = useRef(0)
  // Running estimate of this speaker's speech level (peak chunk RMS this turn,
  // clamped), for the relative "still talking" gate.
  const speechLevelRef = useRef(0)
  // Set once the provider VAD reports speech this turn; switches the mic-level
  // backstop to a longer hold (see SERVER_VAD_BACKSTOP_MS).
  const serverVadSeenRef = useRef(false)
  // End-of-speech ownership for the active turn, from `session.endpointing`.
  // Drives whether the mic-level check endpoints (`client` / `hybrid`) or is
  // only a MAX_LISTEN safety cap (`provider`), and the silence-hold length.
  const endpointingRef = useRef<EndpointingMode>('client')
  const actionsRef = useRef(actions)
  actionsRef.current = actions
  const onStopCommandRef = useRef(onStopCommand)
  onStopCommandRef.current = onStopCommand
  const privacyLockedRef = useRef(privacyLocked)
  privacyLockedRef.current = privacyLocked
  const suppressedRef = useRef(suppressed)
  suppressedRef.current = suppressed
  const errorRef = useRef(error)
  errorRef.current = error
  const statusRef = useRef(status)
  statusRef.current = status
  const watchdogRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Wake-word plumbing. `wakeApiRef` breaks the render-order cycle between
  // `startTurn` (needs the pre-roll) and `useWakeWord` (needs `handleWake`).
  const wakeApiRef = useRef<{
    takeRetainedAudio: (targetRate?: number) => string[]
    reportActivated: () => void
    endActivation: () => void
    sendControl: (cmd: string, fields?: Record<string, unknown>) => void
    diagnostics: { invokeGateEnabled: boolean; provider: string }
  } | null>(null)
  const viaWakeRef = useRef(false)
  /** The wake candidate that opened this turn, and when the turn opened. */
  const wakeCandidateIdRef = useRef<string | null>(null)
  const turnOpenedAtRef = useRef(0)
  /** True once a gate control command has been sent this turn, so we always send the matching close. */
  const gateTurnRef = useRef(false)
  /** `ptt` (button) vs `wake` (keyword). A wake turn tolerates leading silence,
   *  suppresses the listening cue, and dismisses an empty / keyword-only result
   *  silently — see docs/voice-activation-ux-mvp.md. */
  const activationStyleRef = useRef<'ptt' | 'wake'>('ptt')
  const [activationStyle, setActivationStyle] = useState<'ptt' | 'wake'>('ptt')
  /** Wake turn only: true from activation until *content* speech (past the
   *  keyword) is seen — on the live mic, or as a non-wake-phrase transcript
   *  token. While set, provider VAD events and the mic-RMS endpointer are
   *  ignored: they fire on the keyword sitting in the flushed pre-roll. */
  const awaitingContentRef = useRef(false)
  /** Wake turn only: set once content speech has been gated in. A wake turn that
   *  ends with this still false never carried a command — abandon it silently. */
  const contentSpeechSeenRef = useRef(false)
  /** Wake turn: a final transcript (not the mic level) confirmed the command.
   *  The live mic may then carry only room tone — a one-breath command sits in
   *  the pre-roll — so the steady-noise check must not disarm `spoke`. */
  const transcriptConfirmedRef = useRef(false)
  const contentTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  /** Wake turn only: quietest live-mic frame seen over the first
   *  `WAKE_FLOOR_WINDOW_MS` (the room/mic noise floor the content gate is judged
   *  against), and the count of consecutive frames currently clearing that bar.
   *  Both reset per turn in `startTurn`. */
  const wakeFloorRef = useRef(Infinity)
  const wakeContentRunRef = useRef(0)
  /** Room/mic noise floor sampled from the quiet before speech this turn (the
   *  per-frame minimum, post-AEC-settle, pre-`spoke`). Lifts the end-of-speech
   *  gate above a noisy far-field feed — see `NOISE_FLOOR_MULT`. Reset per turn. */
  const noiseFloorRef = useRef(Infinity)
  /** The lowest steady level heard this turn (see `STEADY_NOISE_RATIO`), with
   *  the recent frames it is judged over. Reset per turn. */
  const steadyNoiseRef = useRef(Infinity)
  const recentFramesRef = useRef<number[]>([])
  /** Count of consecutive frames currently clearing `voiceGate` in `handleLevel`
   *  (see `SILENCE_RESET_FRAMES`). Reset per turn and whenever a frame falls
   *  back under the gate. */
  const aboveGateRunRef = useRef(0)
  /** Wake turn: `performance.now()` of the detector fire, and the keyword's end
   *  as an offset into this session's input audio (the flushed pre-roll starts
   *  at 0; -1 when unknown). Lets a provider VAD offset be placed relative to
   *  the keyword. */
  const wakeFiredAtRef = useRef(0)
  const keywordEndAudioMsRef = useRef(-1)
  /** The provider VAD's last word on whether the user is speaking (tracked even
   *  while the content gate ignores its events). */
  const vadSpeakingRef = useRef(false)
  /** Wake turn, content gate still open: the provider reported a stop whose
   *  speech ran past the keyword, with no `speech-started` since, so the command
   *  already finished. Ends the turn as soon as a transcript confirms it. */
  const pendingStopRef = useRef(false)
  /** Set when that confirmation lands before the turn is `listening` (a fast
   *  transcript during connect); the handoff ends the turn instead. */
  const endOnListenRef = useRef(false)
  /** Wake turn, gate still open: when content-level audio (pre-roll past the
   *  keyword, or live mic) was last heard, and the loudest live frame. Seed the
   *  end-of-speech state when a transcript opens the gate, instead of "now". */
  const lastAboveBarAtRef = useRef(0)
  const awaitingPeakRef = useRef(0)
  /** One end-of-speech record per turn for the debug capture / voice trace;
   *  times are ms since activation (`turnOpenedAtRef`). */
  const endpointRef = useRef<Record<string, unknown>>({})

  const clearWatchdog = useCallback(() => {
    if (watchdogRef.current) {
      clearTimeout(watchdogRef.current)
      watchdogRef.current = null
    }
  }, [])

  const clearContentTimeout = useCallback(() => {
    if (contentTimeoutRef.current) {
      clearTimeout(contentTimeoutRef.current)
      contentTimeoutRef.current = null
    }
  }, [])

  const sinceActivation = useCallback(
    (at: number = performance.now()) => Math.round(at - turnOpenedAtRef.current),
    [],
  )
  const recordEndpoint = useCallback((key: string, value: unknown) => {
    endpointRef.current[key] = value
  }, [])
  const appendEndpoint = useCallback((key: string, value: unknown) => {
    const list = endpointRef.current[key]
    if (Array.isArray(list)) list.push(value)
    else endpointRef.current[key] = [value]
  }, [])

  /** Content speech (past the keyword) is now flowing on a wake turn: stop
   *  ignoring provider VAD and the mic-RMS endpointer, and let the turn endpoint
   *  normally from here. `via` is what proved it: a run of live-mic frames, or a
   *  final transcript past the wake phrase. */
  const clearContentGate = useCallback(
    (via: 'mic' | 'transcript' | 'vad') => {
      if (!awaitingContentRef.current) return
      awaitingContentRef.current = false
      contentSpeechSeenRef.current = true
      wakeContentRunRef.current = 0
      // The wake floor window sampled the same room tone; carry it over so the
      // end-of-speech gate below is lifted off a noisy far-field feed from frame one.
      noiseFloorRef.current = Math.min(noiseFloorRef.current, wakeFloorRef.current)
      // Content speech was heard — the user has started talking. Arm the normal
      // end-of-speech state so a provider `speech-stopped` (or the mic-RMS hold)
      // from here can finalise the turn; the keyword→command gap is behind us.
      spokeRef.current = true
      const now = performance.now()
      if (via === 'mic' || via === 'vad') {
        // Talking on the live mic right now, or the provider just reported the
        // command's end (the caller ends the turn); any earlier stop is spent.
        lastVoiceAtRef.current = now
        pendingStopRef.current = false
      } else if (vadSpeakingRef.current) {
        // The provider hears them still talking: its `speech-stopped` ends the turn.
        serverVadSeenRef.current = true
        lastVoiceAtRef.current = now
      } else {
        // A transcript lands well after the words. Measure the silence hold from
        // when content-level audio was last actually heard (pre-roll or live mic),
        // not from the transcript's arrival, which stamped a fresh full backstop
        // onto every transcript-opened wake turn.
        lastVoiceAtRef.current = Math.max(lastAboveBarAtRef.current, listenStartRef.current)
        if (awaitingPeakRef.current > 0) {
          speechLevelRef.current = Math.min(
            Math.max(speechLevelRef.current, awaitingPeakRef.current),
            SPEECH_LEVEL_CEILING,
          )
        }
      }
      clearContentTimeout()
      recordEndpoint('gate_open', via)
      recordEndpoint('gate_open_ms', sinceActivation(now))
      timelineRef.current?.mark('wake-content-detected', { via })
      // The provider already reported the command's end while the gate was shut,
      // and nothing since says they resumed: the turn is over.
      if (via === 'transcript' && pendingStopRef.current && !vadSpeakingRef.current) {
        pendingStopRef.current = false
        if (statusRef.current === 'listening') endUserTurnRef.current('server-vad-pending')
        else endOnListenRef.current = true
      }
    },
    [clearContentTimeout, recordEndpoint, sinceActivation],
  )

  /** Wake turn: place the keyword in the flushed pre-roll and read its levels,
   *  which never pass through `handleLevel`. Seeds the room floor from audio
   *  before the keyword (live-mic frames may already be the command) and the
   *  last time content-level speech was heard after it. */
  const seedFromPreroll = useCallback(
    (chunks: string[], sampleRate: number) => {
      const profile = prerollProfile(chunks, sampleRate, micSource.inputGainLinear ?? 1)
      recordEndpoint('preroll_ms', Math.round(profile.durationMs))
      if (!wakeFiredAtRef.current || !profile.durationMs) return
      const flushedAt = performance.now()
      const keywordEnd = Math.max(0, profile.durationMs - (flushedAt - wakeFiredAtRef.current))
      keywordEndAudioMsRef.current = keywordEnd
      recordEndpoint('keyword_end_audio_ms', Math.round(keywordEnd))
      const room = roomFloorBefore(profile, keywordEnd)
      if (Number.isFinite(room)) wakeFloorRef.current = Math.min(wakeFloorRef.current, room)
      const floor = Number.isFinite(room)
        ? Math.min(Math.max(room, SPEECH_RMS_FLOOR), WAKE_FLOOR_CEILING)
        : SPEECH_RMS
      const bar = Math.max(WAKE_CONTENT_RMS, floor * WAKE_CONTENT_FLOOR_MULT)
      const voicedEnd = lastVoicedAfter(profile, keywordEnd + KEYWORD_STOP_MARGIN_MS, bar)
      if (voicedEnd !== null) {
        lastAboveBarAtRef.current = flushedAt - (profile.durationMs - voicedEnd)
        recordEndpoint('preroll_voice_end_audio_ms', voicedEnd)
      }
    },
    [recordEndpoint],
  )

  const holdReplyRef = useRef(false)
  // The interim wake gate said `hold`: the command must also open with "…control".
  const keywordRequiredRef = useRef(false)
  const heldEventsRef = useRef<VoiceEvent[]>([])
  const holdTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const clearReplyHold = useCallback(() => {
    if (holdTimerRef.current) clearTimeout(holdTimerRef.current)
    holdTimerRef.current = null
    holdReplyRef.current = false
    keywordRequiredRef.current = false
    heldEventsRef.current = []
  }, [])

  const teardown = useCallback(() => {
    clearWatchdog()
    clearContentTimeout()
    clearReplyHold()
    awaitingContentRef.current = false
    setActivationStyle('ptt')
    lagRef.current?.stop()
    sessionRef.current?.close()
    sessionRef.current = null
    micRef.current?.stop()
    micRef.current = null
    setMicActive(false)
    sinkRef.current?.flush()
    turnCompleteRef.current = false
    sinkBusyRef.current = false
    // If this turn drove the on-device Invoke gate (push-to-talk or a wake
    // activation), tell it the turn — including playback — is over so it returns
    // to OFF. Harmless no-ops for every other wake provider and for a
    // kws-opened gate that never saw `ptt_start`.
    if (gateTurnRef.current) {
      wakeApiRef.current?.sendControl('ptt_stop')
      wakeApiRef.current?.endActivation()
      gateTurnRef.current = false
    }
    voiceDebugRecorder.endTurn()
  }, [clearWatchdog, clearContentTimeout, clearReplyHold])

  const finishTurn = useCallback(() => {
    if (timelineRef.current) {
      lagRef.current?.stop()
      timelineRef.current.mark('main-thread-lag', lagRef.current?.summary())
      if (sinkRef.current) timelineRef.current.mark('audio-arrival', sinkRef.current.arrivalStats())
      timelineRef.current.mark('turn-finished')
      console.info('[voice] turn timeline —', timelineRef.current.summary())
      recordVoiceTurn({
        ok: true,
        ...timelineRef.current.toReport(),
        audio: sinkRef.current?.arrivalStats(),
        lag: lagRef.current?.summary(),
      })
      timelineRef.current = null
    }
    voiceDebugRecorder.note({ transcript: transcriptRef.current })
    teardown()
    setStatus((current) => (current === 'unavailable' ? current : 'idle'))
  }, [teardown])

  const maybeFinish = useCallback(() => {
    if (!turnCompleteRef.current) return
    if (sinkBusyRef.current || sinkRef.current?.pending()) return
    finishTurn()
  }, [finishTurn])

  const recordFailure = useCallback((next: VoiceError) => {
    if (timelineRef.current) {
      lagRef.current?.stop()
      timelineRef.current.mark('main-thread-lag', lagRef.current?.summary())
      if (sinkRef.current) timelineRef.current.mark('audio-arrival', sinkRef.current.arrivalStats())
      timelineRef.current.mark('failed', { kind: next.kind })
      console.info('[voice] turn timeline (failed) —', timelineRef.current.summary())
      recordVoiceTurn({
        ok: false,
        failureKind: next.kind,
        ...timelineRef.current.toReport(),
        audio: sinkRef.current?.arrivalStats(),
        lag: lagRef.current?.summary(),
      })
      timelineRef.current = null
    }
    voiceDebugRecorder.note({
      outcome: 'failed',
      failureKind: next.kind,
      transcript: transcriptRef.current,
    })
    teardown()
    failuresRef.current += 1
    setError(next)
    setStatus(failuresRef.current >= MAX_CONSECUTIVE_FAILURES ? 'unavailable' : 'error')
  }, [teardown])

  // After the user's turn ends, the model should start responding (audio, text,
  // or another tool call) within a few seconds. It has been observed to instead
  // go silent for over a minute and then drop the socket with a server error;
  // rather than leave the UI stuck in "Thinking…", give up and let the person
  // retry. Re-armed on every sign of progress.
  const armWatchdog = useCallback(() => {
    clearWatchdog()
    watchdogRef.current = setTimeout(() => {
      timelineRef.current?.mark('response-watchdog-fired')
      recordFailure({
        kind: 'session',
        message: 'The assistant stopped responding. Tap to try again.',
      })
    }, RESPONSE_TIMEOUT_MS)
  }, [clearWatchdog, recordFailure])

  // A wake turn stopped in its first seconds labels its captured clip
  // `false_wake` (only when the clip is known — never a guess at another one).
  const reportEarlyWakeStop = useCallback(() => {
    const candidateId = wakeCandidateIdRef.current
    if (activationStyleRef.current !== 'wake' || !candidateId) return
    if (performance.now() - turnOpenedAtRef.current > FALSE_WAKE_WINDOW_MS) return
    postFalseWake(apiBaseUrl, candidateId)
  }, [apiBaseUrl])

  const processEvent = useCallback(
    (event: VoiceEvent) => {
      switch (event.type) {
        case 'user-transcript':
          // "Mission Control, stop": end whatever this turn is doing — listening,
          // thinking or already speaking — with no reply and no feedback.
          if (event.final && isStopCommand(withoutWakePhrase(event.text))) {
            timelineRef.current?.mark('stop-command')
            voiceDebugRecorder.note({ outcome: 'stopped', transcript: { user: event.text, assistant: '' } })
            voiceDebugRecorder.noteStop('voice')
            // A stop that silenced something was a real request, not a false wake.
            if (!onStopCommandRef.current?.()) reportEarlyWakeStop()
            finishTurn()
            break
          }
          // A transcript is progress. Without this the watchdog kept counting
          // from `endUserTurn` while the model was demonstrably working, and a
          // turn that transcribed late but was otherwise fine got killed.
          if (statusRef.current === 'thinking' || statusRef.current === 'speaking') armWatchdog()
          // First settled words past the wake phrase open the content gate — the
          // keyword→command silence has been ridden out. (The mic-RMS path in
          // `handleLevel` is the other trigger.) Interim hypotheses are ignored:
          // a partial "mission…" of the keyword itself would otherwise open it.
          if (
            awaitingContentRef.current &&
            event.final &&
            withoutWakePhrase(event.text).length > 0
          ) {
            transcriptConfirmedRef.current = true
            clearContentGate('transcript')
          }
          if (event.final && endpointRef.current.transcript_final_ms === undefined) {
            recordEndpoint('transcript_final_ms', sinceActivation())
          }
          if (event.final) {
            // Full transcript-so-far from the provider — replace, don't append,
            // so a revised hypothesis supersedes the earlier one.
            finalUserRef.current = event.text
            interimUserRef.current = ''
            setTranscript((t) => ({ ...t, user: finalUserRef.current }))
          } else if (!finalUserRef.current) {
            // Preview only, and only while nothing settled has arrived yet.
            interimUserRef.current = event.text
            setTranscript((t) => ({ ...t, user: interimUserRef.current }))
          }
          break
        case 'assistant-transcript':
          if (statusRef.current === 'thinking' || statusRef.current === 'speaking') armWatchdog()
          setTranscript((t) => ({ ...t, assistant: t.assistant + event.text }))
          break
        case 'audio': {
          armWatchdog()
          voiceDebugRecorder.markReplyStart()
          if (endpointRef.current.first_audio_ms === undefined) recordEndpoint('first_audio_ms', sinceActivation())
          // Enqueue first; only mark the sink busy if a buffer was actually
          // scheduled, so a decode failure can't wedge the turn in 'speaking'.
          const queued = sinkRef.current?.enqueue(event.data) ?? false
          if (queued) sinkBusyRef.current = true
          setStatus((current) => (current === 'listening' ? current : 'speaking'))
          break
        }
        case 'tool-call':
          armWatchdog()
          dispatchToolCall(event.name, event.args, {
            actions: actionsRef.current,
            apiBaseUrl,
            privacyLocked: privacyLockedRef.current,
            userTranscript: finalUserRef.current || undefined,
            turnAudio: () => turnAudioRef.current.clip(),
          })
            .then((result) => {
              armWatchdog()
              voiceDebugRecorder.noteToolCall({ name: event.name, args: event.args, result })
              // The provider formats this for its own wire contract (`{ output }`
              // for Gemini, a JSON string for the Azure relay).
              sessionRef.current?.respondTool(event.id, event.name, result)
            })
            .catch((cause: unknown) =>
              sessionRef.current?.respondTool(event.id, event.name, {
                ok: false,
                error: String(cause),
              }),
            )
          break
        case 'generation-complete':
          // All the audio that is coming has been sent. Release the jitter
          // buffer — otherwise a tail shorter than the cushion is never
          // scheduled, and the last word of the reply is simply lost (the
          // previous run flushed with `stillQueued: 1`).
          //
          // `turnComplete` is *not* a dependable follow-up: the server withholds
          // it until it thinks playback has finished, and on a reply arriving at
          // 0.26x real time it did not come at all before the 12 s watchdog
          // killed a turn that had already said everything it had to say. Treat
          // generation-complete as the end of the model's work and give the sink
          // a bounded window to play out.
          clearWatchdog()
          turnCompleteRef.current = true
          sinkRef.current?.finalizeStream()
          if (sinkRef.current?.pending()) {
            watchdogRef.current = setTimeout(finishTurn, PLAYOUT_GRACE_MS)
            maybeFinish()
          } else {
            finishTurn()
          }
          break
        case 'waiting-for-input':
          // The model has nothing to say because we sent it nothing to answer.
          // That is our bug to fix upstream, not an assistant failure — end the
          // turn quietly instead of holding "Thinking…" until the watchdog.
          if (statusRef.current === 'thinking') {
            console.info('[voice] server is waiting for input — ending an empty turn')
            finishTurn()
          }
          break
        case 'interrupted':
          // A real barge-in can only happen while the mic is live. Once the
          // user has released and we're waiting on / playing the reply, an
          // `interrupted` is spurious and must not discard the response audio.
          if (statusRef.current === 'listening') {
            sinkRef.current?.flush()
            sinkBusyRef.current = false
          } else {
            console.info('[voice] ignoring interrupted outside listening', {
              status: statusRef.current,
            })
          }
          break
        case 'turn-complete':
        case 'closing':
          // The server usually closes the socket right after `turnComplete`,
          // while the reply audio is still playing out of the local buffer.
          // Mark the turn done and let the sink drain rather than cutting it.
          clearWatchdog()
          turnCompleteRef.current = true
          if (event.type === 'closing' && !sessionRef.current) break
          // No more audio is coming, so release whatever is still sitting in the
          // jitter buffer instead of waiting for a cushion that will never fill.
          sinkRef.current?.finalizeStream()
          if (sinkRef.current?.pending()) {
            // Safety net: force-finish if the buffer never drains.
            watchdogRef.current = setTimeout(finishTurn, PLAYOUT_GRACE_MS)
            maybeFinish()
          } else {
            finishTurn()
          }
          break
        case 'error':
          recordFailure({ kind: event.kind, message: event.error.message || FALLBACK_MESSAGE[event.kind] })
          break
        case 'diagnostic':
          // Local / Hybrid pipeline trace. The provider already logs it and
          // stashes the full object on `window.__voiceLocal`; mark the turn.
          timelineRef.current?.mark('local-diagnostic', {
            disposition: String((event.data as Record<string, unknown>)?.disposition ?? ''),
            intent: String((event.data as Record<string, unknown>)?.intent ?? ''),
          })
          break
        case 'escalation':
          // The local layer handed this turn to the cloud. There is no cloud
          // text path wired yet — the following `assistant-transcript` carries
          // the user-facing note; just mark it for the bake-off timeline.
          timelineRef.current?.mark('escalation', { reason: event.reason, tier: event.tier })
          break
        case 'speech-started':
          // On a wake turn the flushed pre-roll carries the keyword; the
          // provider VAD hears *that* first. Ignore it until real content speech
          // has opened the gate (docs/voice-activation-ux-mvp.md).
          vadSpeakingRef.current = true
          appendEndpoint('vad_start_ms', sinceActivation())
          if (event.audio_ms !== undefined) appendEndpoint('vad_start_audio_ms', event.audio_ms)
          if (awaitingContentRef.current) {
            // They are talking again; an earlier stop no longer marks the end.
            pendingStopRef.current = false
            timelineRef.current?.mark('server-speech-started', { ignored: 'awaiting-content' })
            break
          }
          // The provider VAD (`endpointing: hybrid` / `provider`) heard the user
          // begin. Trust it to endpoint the turn; the mic-level check relaxes to
          // a long backstop from here (SERVER_VAD_BACKSTOP_MS).
          serverVadSeenRef.current = true
          spokeRef.current = true
          lastVoiceAtRef.current = performance.now()
          timelineRef.current?.mark('server-speech-started')
          break
        case 'speech-stopped':
          // Semantic VAD does not endpoint an incomplete phrase ("set a timer
          // for…"), so this is a trustworthy end-of-turn — more so than the
          // raw-energy backstop. In `hybrid` mode `endActivity` still goes out
          // from `endUserTurn` to finalise; in `provider` mode it is a no-op and
          // the reply is already on its way.
          // Same as `speech-started`: while the keyword→command gap is open this
          // fires on the keyword in the pre-roll, not on an actual end of turn.
          // Unless the stop's audio offset shows its speech ran past the keyword:
          // then it is the command's end, kept until a transcript confirms it.
          vadSpeakingRef.current = false
          appendEndpoint('vad_stop_ms', sinceActivation())
          if (event.audio_ms !== undefined) appendEndpoint('vad_stop_audio_ms', event.audio_ms)
          if (awaitingContentRef.current) {
            const pastKeyword =
              event.audio_ms !== undefined &&
              keywordEndAudioMsRef.current >= 0 &&
              event.audio_ms - PROVIDER_VAD_SILENCE_MS >= keywordEndAudioMsRef.current + KEYWORD_STOP_MARGIN_MS
            const commandStop =
              pastKeyword &&
              event.audio_ms! - PROVIDER_VAD_SILENCE_MS >= keywordEndAudioMsRef.current + VAD_CONTENT_MIN_MS
            if (commandStop) {
              timelineRef.current?.mark('server-speech-stopped', { via: 'vad-content' })
              clearContentGate('vad')
              if (statusRef.current === 'listening') endUserTurnRef.current('server-vad-content')
              else endOnListenRef.current = true
              break
            }
            if (pastKeyword) pendingStopRef.current = true
            timelineRef.current?.mark('server-speech-stopped', {
              ignored: pastKeyword ? 'pending-content' : 'awaiting-content',
            })
            break
          }
          // Wake turn with the gate already open: a stop whose speech ended on the
          // keyword is still the keyword's own stop. A close talker's keyword tail
          // can open the mic gate before it lands, and ending on it cut every
          // command off in the keyword→command pause (2026-12-09, four turns).
          if (
            event.audio_ms !== undefined &&
            keywordEndAudioMsRef.current >= 0 &&
            event.audio_ms - PROVIDER_VAD_SILENCE_MS < keywordEndAudioMsRef.current + KEYWORD_STOP_MARGIN_MS
          ) {
            timelineRef.current?.mark('server-speech-stopped', { ignored: 'keyword-stop' })
            break
          }
          serverVadSeenRef.current = true
          timelineRef.current?.mark('server-speech-stopped')
          if (
            statusRef.current === 'listening' &&
            spokeRef.current &&
            performance.now() - listenStartRef.current >= MIN_LISTEN_MS
          ) {
            endUserTurnRef.current('server-vad')
          }
          break
        case 'open':
          break
      }
    },
    [
      apiBaseUrl,
      armWatchdog,
      clearContentGate,
      clearWatchdog,
      finishTurn,
      maybeFinish,
      recordFailure,
      reportEarlyWakeStop,
      appendEndpoint,
      recordEndpoint,
      sinceActivation,
    ],
  )

  // Wake turns hold the reply until a final transcript carries a real command
  // (see REPLY_HOLD_GRACE_MS); everything else goes straight to `processEvent`.
  const handleEvent = useCallback(
    (event: VoiceEvent) => {
      if (!holdReplyRef.current) {
        processEvent(event)
        return
      }
      if (event.type === 'user-transcript' && event.final) {
        const command = withoutWakePhrase(event.text)
        if (command && keywordRequiredRef.current && !hasKeywordLead(event.text)) {
          // Held by the wake gate and no keyword in the transcript: almost
          // certainly background speech the transcriber turned into a "command".
          timelineRef.current?.mark('reply-dropped-no-keyword')
          voiceDebugRecorder.note({ outcome: 'abandoned', transcript: { user: event.text, assistant: '' } })
          finishTurn()
          return
        }
        if (command && !isStopCommand(command)) {
          // A real request: release, then replay what was held, in order.
          const held = heldEventsRef.current
          clearReplyHold()
          timelineRef.current?.mark('reply-released', { held: held.length })
          processEvent(event)
          for (const e of held) processEvent(e)
          return
        }
        processEvent(event) // keyword-only keeps waiting; a stop word ends the turn
        return
      }
      if (HELD_EVENTS.has(event.type)) {
        heldEventsRef.current.push(event)
        if (event.type === 'audio' || event.type === 'tool-call') armWatchdog()
        if (COMPLETION_EVENTS.has(event.type) && !holdTimerRef.current) {
          holdTimerRef.current = setTimeout(() => {
            holdTimerRef.current = null
            if (!holdReplyRef.current) return
            timelineRef.current?.mark('reply-dropped-no-command')
            voiceDebugRecorder.note({ outcome: 'abandoned' })
            finishTurn()
          }, REPLY_HOLD_GRACE_MS)
        }
        return
      }
      processEvent(event)
    },
    [armWatchdog, clearReplyHold, finishTurn, processEvent],
  )

  const endUserTurn = useCallback(
    (reason: string) => {
      if (statusRef.current !== 'listening') return
      // Flip the ref synchronously so the mic callback stops forwarding audio
      // this same tick, before React re-renders.
      statusRef.current = 'thinking'
      timelineRef.current?.mark('user-turn-end', { reason, spoke: spokeRef.current })
      recordEndpoint('reason', reason)
      recordEndpoint('spoke', spokeRef.current)
      recordEndpoint('turn_end_ms', sinceActivation())
      if (lastVoiceAtRef.current > 0) recordEndpoint('last_voice_ms', sinceActivation(lastVoiceAtRef.current))
      if (Number.isFinite(noiseFloorRef.current)) recordEndpoint('noise_floor', round4(noiseFloorRef.current))
      if (Number.isFinite(wakeFloorRef.current)) recordEndpoint('wake_floor', round4(wakeFloorRef.current))
      recordEndpoint('speech_level', round4(speechLevelRef.current))
      micRef.current?.stop()
      micRef.current = null
      setMicActive(false)
      clearContentTimeout()
      // A wake turn that never gated in content speech (keyword only, a false
      // wake on the TV, a walk-away) has nothing for the model to answer. Drop
      // it without asking for a response — no spoken non-answer on top of a
      // missed activation. Once content *was* heard, an explicit Stop tap still
      // submits, threshold or not. See docs/voice-activation-ux-mvp.md.
      if (activationStyleRef.current === 'wake' && !contentSpeechSeenRef.current) {
        awaitingContentRef.current = false
        timelineRef.current?.mark('turn-abandoned-empty', { reason })
        voiceDebugRecorder.note({ outcome: 'abandoned' })
        if (reason === 'tap') {
          voiceDebugRecorder.noteStop('tap')
          reportEarlyWakeStop()
        }
        finishTurn()
        return
      }
      // Nothing above the speech threshold was ever heard *and* nobody asked us
      // to submit, so there is nothing for the model to answer. Asking anyway and
      // then failing on the response watchdog blames the assistant for an empty
      // question — end quietly and leave the kiosk ready for another tap.
      //
      // An explicit Stop tap is deliberate and always submits, threshold or not:
      // the person decided they were done, and a quiet voice that never crossed
      // SPEECH_RMS is exactly the case where they most need it to go through.
      if (!spokeRef.current && AUTO_ABANDON_REASONS.has(reason)) {
        if (activationStyleRef.current !== 'wake' && turnPeakRmsRef.current < MIC_DEAD_RMS) {
          timelineRef.current?.mark('mic-too-quiet', { peakRms: turnPeakRmsRef.current })
          recordFailure({ kind: 'microphone', message: MIC_TOO_QUIET_MESSAGE })
          return
        }
        timelineRef.current?.mark('turn-abandoned-no-speech')
        voiceDebugRecorder.note({ outcome: 'abandoned' })
        finishTurn()
        return
      }
      sessionRef.current?.endActivity()
      setStatus('thinking')
      armWatchdog()
    },
    [armWatchdog, clearContentTimeout, finishTurn, recordEndpoint, recordFailure, reportEarlyWakeStop, sinceActivation],
  )

  const stopTurn = useCallback(() => endUserTurn('tap'), [endUserTurn])

  // `handleEvent` is defined above `endUserTurn`; the provider VAD path needs to
  // reach it, so bounce through a ref.
  const endUserTurnRef = useRef(endUserTurn)
  endUserTurnRef.current = endUserTurn

  // Called ~every 100 ms with the mic RMS while listening. Backstop for the
  // provider VAD: ends the turn after a clear pause once speech has been heard,
  // or at the hard cap.
  const handleLevel = useCallback(
    (rms: number) => {
      if (statusRef.current !== 'listening') return
      const now = performance.now()
      const listenedMs = now - listenStartRef.current

      peakRmsRef.current = Math.max(peakRmsRef.current, rms)
      turnPeakRmsRef.current = Math.max(turnPeakRmsRef.current, rms)

      // Wake turn: sample the room/mic noise floor (per-frame minimum) over the
      // opening window, so the content gate below can be judged relative to it.
      // A far-field mic's floor and an on-device passthrough gate's room audio
      // routinely sit near a fixed 0.01 gate; the keyword→command silence must
      // not read as the command starting.
      if (awaitingContentRef.current && listenedMs < WAKE_FLOOR_WINDOW_MS) {
        wakeFloorRef.current = Math.min(wakeFloorRef.current, rms)
      }
      // Steady stretches are room noise whenever they occur — a voice never holds
      // that still — and a lower floor only makes the endpointer more patient.
      const frames = recentFramesRef.current
      frames.push(rms)
      if (frames.length > STEADY_NOISE_FRAMES) frames.shift()
      const low = Math.min(...frames)
      if (
        frames.length === STEADY_NOISE_FRAMES &&
        Math.max(...frames) <= low * STEADY_NOISE_RATIO &&
        low <= STEADY_NOISE_MAX &&
        low < steadyNoiseRef.current
      ) {
        steadyNoiseRef.current = low
        // If nothing yet rose above this steady level, what armed `spoke` was the
        // room itself (a loud floor clears the absolute gate before it can be
        // measured) — disarm it, or the turn would end before anyone spoke.
        if (
          spokeRef.current &&
          !transcriptConfirmedRef.current &&
          speechLevelRef.current <= low * STEADY_NOISE_RATIO
        ) {
          spokeRef.current = false
          aboveGateRunRef.current = 0
        }
      }

      // While the echo canceller converges, keep the silence clock fresh but
      // don't trust the level enough to arm `spoke` or grow the speech-level
      // estimate — residual cue/echo is still leaking through.
      if (listenedMs < AEC_SETTLE_MS) {
        lastVoiceAtRef.current = now
        return
      }

      // Wake turn, keyword→command gap still open: watch only for the *command*
      // starting — a sustained run of frames clearly above the sampled floor. No
      // endpointing here: the provider VAD and the silence hold would both trip
      // on the keyword sitting in the flushed pre-roll. Only the hard cap and
      // `WAKE_CONTENT_TIMEOUT_MS` (a separate timer) end the turn.
      if (awaitingContentRef.current) {
        const floor = Number.isFinite(wakeFloorRef.current)
          ? Math.min(Math.max(wakeFloorRef.current, SPEECH_RMS_FLOOR), WAKE_FLOOR_CEILING)
          : SPEECH_RMS
        const bar = Math.max(WAKE_CONTENT_RMS, floor * WAKE_CONTENT_FLOOR_MULT)
        if (rms >= bar) {
          lastAboveBarAtRef.current = now
          awaitingPeakRef.current = Math.max(awaitingPeakRef.current, rms)
          wakeContentRunRef.current += 1
          if (wakeContentRunRef.current >= WAKE_CONTENT_FRAMES) {
            // clearContentGate() arms `spoke` / `lastVoiceAt`; seed the speaker's
            // running speech level too so the relative "still talking" gate works.
            speechLevelRef.current = Math.min(
              Math.max(rms, speechLevelRef.current),
              SPEECH_LEVEL_CEILING,
            )
            clearContentGate('mic')
          }
        } else {
          wakeContentRunRef.current = 0
          if (listenedMs >= MAX_LISTEN_MS) endUserTurn('wake-content-timeout')
        }
        return
      }

      // Sample the room/mic noise floor from the quiet before the first speech
      // (per-frame minimum), so "silence" below is judged against this room
      // rather than only an absolute number. Restricted to sub-
      // `NOISE_FLOOR_SAMPLE_CEILING` frames so a command that starts with no
      // leading pause never seeds the floor from its own speech — and never
      // updated once `spoke`, so a sentence's quiet tail can't lower it either.
      if (!spokeRef.current && rms < NOISE_FLOOR_SAMPLE_CEILING) {
        noiseFloorRef.current = Math.min(noiseFloorRef.current, rms)
      }

      if (rms > speechLevelRef.current) {
        speechLevelRef.current = Math.min(rms, SPEECH_LEVEL_CEILING)
      }
      // "Still talking" is judged relative to this speaker's own speech level,
      // floored, so the quiet tail of a sentence still counts. `endpointFloor`
      // lifts that floor to a multiple of the sampled room tone when one was
      // measured, so a continuous far-field feed whose noise never drops below
      // the fixed `SPEECH_RMS_FLOOR` still reads as silence when speech stops.
      // The same floor also raises the first-arm gate, so that noise cannot open
      // a turn on its own either.
      const quietFloor = Number.isFinite(noiseFloorRef.current)
        ? Math.min(
            Math.max(SPEECH_RMS_FLOOR, noiseFloorRef.current * NOISE_FLOOR_MULT),
            NOISE_FLOOR_CEILING,
          )
        : SPEECH_RMS_FLOOR
      // A steady room louder than the quiet-room cap: gate just above it instead.
      const endpointFloor =
        Number.isFinite(steadyNoiseRef.current) && steadyNoiseRef.current * NOISE_FLOOR_MULT > NOISE_FLOOR_CEILING
          ? Math.max(quietFloor, steadyNoiseRef.current * STEADY_NOISE_MULT)
          : quietFloor
      const voiceGate = spokeRef.current
        ? Math.max(endpointFloor, speechLevelRef.current * SPEECH_LEVEL_FRACTION)
        : Math.max(SPEECH_RMS, endpointFloor)

      if (now - levelLoggedAtRef.current > 1_000) {
        levelLoggedAtRef.current = now
        console.info('[voice] mic level', {
          peakRms: Math.round(peakRmsRef.current * 1000) / 1000,
          gate: Math.round(voiceGate * 1000) / 1000,
          spoke: spokeRef.current,
          endpointing: endpointingRef.current,
          serverVad: serverVadSeenRef.current,
          listenedMs: Math.round(listenedMs),
        })
        peakRmsRef.current = 0
      }

      if (rms >= voiceGate) {
        // A single frame over the gate is not trusted on its own — see
        // `SILENCE_RESET_FRAMES`. Only a short sustained run counts as
        // renewed speech and resets the silence-hold clock.
        aboveGateRunRef.current += 1
        if (aboveGateRunRef.current >= SILENCE_RESET_FRAMES) {
          spokeRef.current = true
          lastVoiceAtRef.current = now
        }
      } else {
        aboveGateRunRef.current = 0
      }

      if (listenedMs < MIN_LISTEN_MS) return

      // `provider` end-of-speech: the provider VAD owns the boundary. The
      // mic-level check does not endpoint — only the hard cap and the Stop tap.
      if (endpointingRef.current === 'provider') {
        if (listenedMs >= MAX_LISTEN_MS) {
          endUserTurn(spokeRef.current ? 'max-listen' : 'max-listen-silent')
        }
        return
      }

      // `hybrid`: the provider's `speech-stopped` is the primary endpoint, so the
      // mic-level check waits the longer backstop. `client`: it is the whole
      // endpointer, so the short hold. A `speech-started` on any provider also
      // switches to the backstop.
      const useBackstop = endpointingRef.current === 'hybrid' || serverVadSeenRef.current
      const hold = useBackstop ? SERVER_VAD_BACKSTOP_MS : SILENCE_HOLD_MS
      if (spokeRef.current && now - lastVoiceAtRef.current >= hold) {
        endUserTurn(useBackstop ? 'silence-backstop' : 'silence')
      } else if (!spokeRef.current && listenedMs >= NO_SPEECH_TIMEOUT_MS) {
        endUserTurn('no-speech')
      } else if (listenedMs >= MAX_LISTEN_MS) {
        endUserTurn(spokeRef.current ? 'max-listen' : 'max-listen-silent')
      }
    },
    [clearContentGate, endUserTurn],
  )

  const startTurn = useCallback(async (opts?: { viaWake?: boolean; requireKeyword?: boolean; wakeCandidateId?: string }) => {
    const viaWake = opts?.viaWake === true
    if (suppressedRef.current) return
    viaWakeRef.current = viaWake
    wakeCandidateIdRef.current = viaWake ? (opts?.wakeCandidateId ?? null) : null
    turnOpenedAtRef.current = performance.now()
    if (!viaWake && (status === 'listening' || status === 'connecting')) return
    if (status === 'unavailable' && errorRef.current?.kind === 'disabled') return
    teardown()
    // `teardown()` resets these to the push-to-talk defaults; set the turn's
    // real activation style right after it.
    activationStyleRef.current = viaWake ? 'wake' : 'ptt'
    setActivationStyle(viaWake ? 'wake' : 'ptt')
    awaitingContentRef.current = viaWake
    contentSpeechSeenRef.current = !viaWake
    transcriptConfirmedRef.current = false
    // After `teardown()` (which clears any hold): a wake turn's reply waits for a command.
    holdReplyRef.current = viaWake
    keywordRequiredRef.current = viaWake && opts?.requireKeyword === true
    wakeFloorRef.current = Infinity
    wakeContentRunRef.current = 0
    noiseFloorRef.current = Infinity
    steadyNoiseRef.current = Infinity
    recentFramesRef.current = []
    keywordEndAudioMsRef.current = -1
    vadSpeakingRef.current = false
    pendingStopRef.current = false
    endOnListenRef.current = false
    lastAboveBarAtRef.current = 0
    awaitingPeakRef.current = 0
    endpointRef.current = {}
    if (!viaWake) wakeFiredAtRef.current = 0
    // Push-to-talk with the on-device Invoke gate layered on: open the gate for
    // this manual turn (a wake activation opened it already). The matching close
    // goes out from `teardown()`.
    const usingGate = wakeApiRef.current?.diagnostics.invokeGateEnabled === true
    gateTurnRef.current = usingGate
    if (usingGate && !viaWake) wakeApiRef.current?.sendControl('ptt_start')
    const timeline = new VoiceTimeline()
    timelineRef.current = timeline
    timeline.mark('tap')
    lagRef.current = new MainThreadLagProbe()
    lagRef.current.start()
    finalUserRef.current = ''
    interimUserRef.current = ''
    setTranscript({ user: '', assistant: '' })
    setError(null)
    setStatus('connecting')

    if (!sinkRef.current) {
      sinkRef.current = new AudioSink(() => {
        sinkBusyRef.current = false
        maybeFinish()
      })
    }
    const mic = new MicCapture()
    micRef.current = mic
    // Must happen synchronously in the Ask button's user gesture so Chrome
    // permits response audio after the asynchronous token/session setup.
    sinkRef.current.activate()
    mic.activate()
    timeline.mark('gesture-setup-done', { sinkState: sinkRef.current.state() })

    try {
      const session = await createVoiceProvider(
        apiBaseUrl,
        handleEvent,
        viaWake ? WAKE_SURFACE : surface,
        timeline,
      )
      sessionRef.current = session
      endpointingRef.current = session.endpointing
      await session.connect()

      // Start retaining the audio this turn sends to the provider (the pre-roll
      // below and then every live-mic chunk) for `window.__voiceDebug`.
      sinkRef.current?.setOutputSampleRate(session.outputSampleRate)

      turnAudioRef.current.begin(session.inputSampleRate)
      voiceDebugRecorder.beginTurn({
        sampleRate: session.inputSampleRate,
        viaWake,
        apiBaseUrl,
        wakeCandidateId: wakeCandidateIdRef.current ?? undefined,
      })
      const { provider, model } = timeline.toReport()
      voiceDebugRecorder.note({ provider: provider ?? null, model: model ?? null, endpoint: endpointRef.current })

      spokeRef.current = false
      lastVoiceAtRef.current = 0
      levelLoggedAtRef.current = 0
      peakRmsRef.current = 0
      turnPeakRmsRef.current = 0
      speechLevelRef.current = 0
      noiseFloorRef.current = Infinity
      steadyNoiseRef.current = Infinity
      recentFramesRef.current = []
      aboveGateRunRef.current = 0
      serverVadSeenRef.current = false
      listenStartRef.current = performance.now()
      // Visual-only acknowledgement for a wake turn (docs/voice-activation-ux-mvp.md
      // §B): the "● Listening" overlay is the whole ack. A cue here routes
      // through the echo-cancelled output so the mic won't hear it — but on a
      // one-shot "Mission Control, what's tomorrow?" it still lands *over* the
      // command, seconds in. Push-to-talk keeps it (wide leading silence, no
      // command in flight yet).
      if (!viaWake) playListeningCue(sinkRef.current)
      // Open the user's turn before any audio frame. Only `client` end-of-speech
      // actually sends an activity marker; `hybrid` / `provider` no-op here.
      session.startActivity()
      if (viaWake) {
        // Flush the audio captured between the wake phrase and now (session
        // setup takes a few seconds; the person is already talking) so the
        // start of the command reaches the model.
        const preroll = wakeApiRef.current?.takeRetainedAudio(session.inputSampleRate) ?? []
        for (const chunk of preroll) {
          session.sendAudio(chunk)
          turnAudioRef.current.append(chunk, 'preroll')
          voiceDebugRecorder.appendChunk(chunk, 'preroll')
        }
        timeline.mark('wake-preroll-flushed', { chunks: preroll.length })
        seedFromPreroll(preroll, session.inputSampleRate)
      }
      try {
        await mic.start(
          (chunk) => {
            // Never send audio after we've closed the activity — a stray frame
            // after `activityEnd` can leave the turn without a transcript or reply.
            if (statusRef.current === 'listening') {
              sessionRef.current?.sendAudio(chunk)
              turnAudioRef.current.append(chunk, 'mic')
              voiceDebugRecorder.appendChunk(chunk, 'mic')
            }
          },
          handleLevel,
          session.inputSampleRate,
        )
      } catch (cause: unknown) {
        throw microphoneError(cause)
      }
      setMicActive(true)
      timeline.mark('mic-started')

      if (viaWake) {
        // The pre-roll (keyword + lead) has been flushed; the live mic owns the
        // turn now. Measure the AEC settle and the content-gate deadline from
        // this handoff, not from connect.
        listenStartRef.current = performance.now()
        // Don't re-arm `awaitingContentRef` here — a fast provider transcript
        // during connect / mic start may already have opened the gate.
        if (awaitingContentRef.current) {
          contentTimeoutRef.current = setTimeout(() => {
            if (awaitingContentRef.current) endUserTurnRef.current('wake-content-timeout')
          }, WAKE_CONTENT_TIMEOUT_MS)
        }
      }

      failuresRef.current = 0
      // Sync so the mic callback's `statusRef` guard is already open.
      statusRef.current = 'listening'
      setStatus('listening')
      if (viaWake) wakeApiRef.current?.reportActivated()
      if (endOnListenRef.current) {
        endOnListenRef.current = false
        endUserTurnRef.current('server-vad-pending')
      }
    } catch (cause: unknown) {
      if (cause instanceof VoiceUnavailableError) {
        teardown()
        setError({ kind: 'disabled', message: cause.message || FALLBACK_MESSAGE.disabled })
        setStatus('unavailable')
        return
      }
      const kind: VoiceErrorKind = cause instanceof VoiceSessionError ? cause.kind : 'unknown'
      const message = cause instanceof Error && cause.message ? cause.message : FALLBACK_MESSAGE[kind]
      recordFailure({ kind, message })
    }
  }, [apiBaseUrl, handleEvent, handleLevel, maybeFinish, recordFailure, seedFromPreroll, status, surface, teardown])

  const dismissError = useCallback(() => {
    setError(null)
    setStatus((current) => (current === 'error' ? 'idle' : current))
  }, [])

  const startTurnRef = useRef(startTurn)
  startTurnRef.current = startTurn

  // A local wake detection enters the exact same flow as tapping Ask. The
  // status flips to `connecting` synchronously here — the immediate on-screen
  // acknowledgement the plan asks for, before any token fetch or Gemini
  // connection. Guarded to `armed` so a stray detection during a turn (the
  // detector is suspended then anyway) or the assistant's own audio cannot open
  // a second session.
  const openWakeTurn = useCallback((requireKeyword: boolean, afterBargeIn: boolean, wakeCandidateId?: string) => {
    // A failed turn's error card must not deafen the appliance until someone
    // taps it: saying the wake phrase again dismisses it and starts a new turn.
    if (statusRef.current === 'error') setError(null)
    else if (afterBargeIn) {
      // The reply was already silenced; status may not have re-rendered to
      // `armed` yet. Only a turn opened meanwhile (a tap) takes precedence.
      if (statusRef.current === 'connecting' || statusRef.current === 'listening') return
    } else if (statusRef.current !== 'armed') return
    statusRef.current = 'connecting'
    activationStyleRef.current = 'wake'
    setActivationStyle('wake')
    setStatus('connecting')
    void startTurnRef.current({ viaWake: true, requireKeyword, wakeCandidateId })
  }, [])

  // Every fire asks the backend's interim wake gate (a few ms on the kiosk;
  // fails open to `accept`): `reject` drops it, and `hold` opens the turn but
  // releases its reply only on a "…control" transcript. A barge-in silences the
  // reply *first* — at once, whatever the gate then decides — so the kiosk's own
  // audio can only bleed into the pre-roll.
  const verdictPendingRef = useRef(false)
  const handleWake = useCallback(
    (event?: WakeEvent) => {
      const status = statusRef.current
      const bargingIn = status === 'speaking' && bargeInRef.current
      if (verdictPendingRef.current || !(status === 'armed' || status === 'error' || bargingIn)) return
      wakeFiredAtRef.current = performance.now()
      if (bargingIn) {
        // Teardown flushes every scheduled audio source and closes the session.
        timelineRef.current?.mark('barge-in')
        voiceDebugRecorder.note({ outcome: 'interrupted' })
        finishTurn()
      }
      verdictPendingRef.current = true
      void requestWakeVerdict(apiBaseUrl, {
        provider: wakeApiRef.current?.diagnostics.provider ?? 'unknown',
        score: event?.score ?? 1,
        kiosk_speaking: bargingIn,
        candidate_id: event?.candidateId,
      }).then((verdict) => {
        verdictPendingRef.current = false
        if (verdict === 'reject') return
        openWakeTurn(verdict === 'hold', bargingIn, event?.candidateId)
      })
    },
    [apiBaseUrl, finishTurn, openWakeTurn],
  )

  // Barge-in runs as if the array's hardware AEC were doing the work: Chrome's
  // own echo cancellation is switched off with it, because its double-talk
  // suppression smears a keyword spoken over (or just after) a reply.
  useEffect(() => {
    micSource.setEchoCancellation(!bargeIn)
  }, [bargeIn])

  // Mic-stream diagnostics to the backend voice trace (`POST /api/voice/debug/mic`):
  // which device and settings each page load actually bound, plus a per-minute
  // level summary. Best effort — a failed POST is dropped.
  useEffect(() => {
    return micSource.onDiagnostic(({ event, details }) => {
      postVoiceDiagnostic(apiBaseUrl, event, { ...details, bargeIn: bargeInRef.current })
    })
  }, [apiBaseUrl])

  const setBargeIn = useCallback((enabled: boolean) => {
    writeBargeInPref(enabled)
    setBargeInState(enabled)
  }, [])

  // `error` is not busy: nothing is playing or listening, and the wake detector
  // stays live so the next "Mission Control" can recover the turn (see handleWake).
  const voiceBusy =
    suppressed ||
    (status !== 'idle' &&
      status !== 'armed' &&
      status !== 'unavailable' &&
      status !== 'error' &&
      !(status === 'speaking' && bargeIn))
  const wake = useWakeWord({ apiBaseUrl, voiceBusy, onWake: handleWake })
  wakeApiRef.current = wake

  // A dialog claimed speech input while a turn was already open (tap, then a
  // notes dictation modal opened mid-turn) — end it rather than let it keep
  // listening/speaking underneath the dialog.
  useEffect(() => {
    if (suppressed) stopTurn()
  }, [suppressed, stopTurn])

  // Surface the armed state through `status` when nothing else is happening, so
  // the Ask button / overlay can show "listening for Mission Control". `armed`
  // behaves like `idle` for every guard.
  useEffect(() => {
    if (status === 'idle' && wake.diagnostics.state === 'armed') setStatus('armed')
    else if (status === 'armed' && wake.diagnostics.state !== 'armed') setStatus('idle')
  }, [status, wake.diagnostics.state])

  // Keep the Invoke gate open through the assistant's reply so a barge-in can
  // interrupt it. `teardown()` sends `done` once the turn (playback included) is
  // fully over, which ends the lease.
  useEffect(() => {
    if (status === 'speaking' && gateTurnRef.current) {
      wakeApiRef.current?.sendControl('hold', { seconds: 30 })
    }
  }, [status])

  useEffect(() => {
    // Pull the lazy SDK chunk and the mic worklet into cache before the first
    // tap so their download is not on the turn's critical path.
    void prewarmVoice()
    return () => {
      teardown()
      sinkRef.current?.close()
      sinkRef.current = null
    }
  }, [teardown])

  return {
    status,
    /** `wake` while a keyword-activated turn is connecting / listening, else
     *  `ptt`. The overlay uses it to show an honest "● Listening" from the
     *  instant of detection (the mic is already live on a wake turn). */
    activationStyle,
    transcript,
    error,
    micActive,
    startTurn,
    stopTurn,
    dismissError,
    wake: wake.diagnostics,
    setWakeEnabled: wake.setEnabled,
    setWakeThreshold: wake.setThreshold,
    setWakeProvider: wake.setProvider,
    setWakeGateEnabled: wake.setGateEnabled,
    bargeIn,
    setBargeIn,
  }
}
