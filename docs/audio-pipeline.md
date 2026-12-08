---
status: reference
summary: Sole authority on mic capture, the one gain stage, sample rates, echo cancellation, and playout.
---

# Audio pipeline

The single authoritative description of how Mission Control captures, processes
and plays audio, and where every audio setting lives. Written because the answer
to "how do I make the microphone hotter?" had grown four plausible answers.

Companion documents cover *why* individual decisions were made — the endpointing
history in `voice-support-plan.md` (eighth and tenth runs), wake-word geometry in
`wake-word-plan.md`, on-device STT in `local-voice-plan.md`. This document covers
the *shape*: one device, one gain, one output bus, and which knob owns what.

## Principles

1. **One microphone.** Exactly one `getUserMedia` stream, one `AudioContext`, one
   capture worklet, for the whole app. `MicSource` (`frontend/src/voice/audio.ts`)
   owns it and reference-counts subscribers. Wake-word detection and the voice
   turn are both just listeners on the same frames. A second capture stack on one
   device is the classic source of "the mic works until the other feature uses
   it". *Which* device that one stream opens is a separate, single decision — see
   **Input device selection**.
2. **One software gain, applied once, as early as possible.** `InputGain`
   (`voice/gain.ts`), inside `MicSource`, upstream of the fan-out. Every consumer
   sees the same gained, ±1-saturated audio and none of them knows it happened.
3. **Nothing competes with that gain.** Enumerated below — this is the rule that
   was actually being broken.
4. **Rates travel with the audio.** No module assumes 16 kHz or 24 kHz. Capture
   rate is `ConversationalVoiceProvider.inputSampleRate`, playback rate is
   `outputSampleRate`, the wake ring buffer's rate is `WAKE_SAMPLE_RATE` (fixed by
   the model). Conversion lives in one place: `voice/pcm.ts`.
5. **One output bus, and everything the appliance plays goes through it.**
   Assistant replies, the listening cue, and the timer chime all render into the
   echo-cancelled output (`voice/aecPlayback.ts`). Anything that bypasses it is
   heard by the open microphone as speech — and is also missed by the Wi-Fi
   speaker tap that forks the same bus (see **Output device selection**).
6. **Level thresholds are acoustic facts; gain is a configuration.** Any decision
   about level is taken at a fixed reference gain, never at whatever gain happens
   to be configured today.

## The capture chain

```
XVF3800 USB array (or OS default)        <- chosen by useAudioInput (see below)
  -> getUserMedia({ channelCount: 1, echoCancellation: true,
                    noiseSuppression: false, autoGainControl: false,
                    deviceId?: { exact | ideal } })
  -> AudioContext (pinned to 48 kHz — a bare context takes the default output
                  device's rate, 16 kHz on the XVF3800, which sent 16 kHz audio
                  labelled 24 kHz to the provider until 2026-12-01)
  -> pcm-capture-worklet.js         4800-sample (~100 ms) Float32 batches
  -> InputGain.apply()              <- THE gain stage; +-1 saturation; peak/RMS/clip
  -> fan-out to every MicSource listener, same buffer:
       |- OpenWakeWordDetector  downsample to 16 kHz -> mel -> embedding -> score
       |                         `- AudioRingBuffer (4 s pre-roll, 16 kHz)
       |- AzureKeywordDetector  downsample to 16 kHz -> WS /api/voice/wake/azure
       |                         `- WakePreroll (4 s of native-rate batches; read
       |                            back with MicCapture's own per-batch downsample,
       |                            so pre-roll + live mic are one seamless stream)
       `- MicCapture            downsample to provider.inputSampleRate
                                 |- floatToPcm16Base64 -> provider.sendAudio()
                                 |                     -> voiceDebugRecorder
                                 `- 300 Hz high-pass -> RMS -> atReferenceGain() -> useVoiceSession
```

The level the turn logic reads is high-passed at 300 Hz (`voice/levelFilter.ts`;
the flushed wake pre-roll is profiled the same way). Only the level: the audio
sent to providers stays full-band. Room hum from a fan, compressor or the mains
(about 126, 180 and 253 Hz on 2026-12-07) barely registers by ear, but full-band
it held the floor at about 0.015 with speech only 2–3× above it. Removing it
roughly doubles that margin. Speech reads about 0.8× its full-band RMS, and the
absolute level thresholds are set against the filtered level.

The `getUserMedia` constraints are deliberate and each has a reason:

| Constraint | Value | Why |
| --- | --- | --- |
| `channelCount` | `1` | Every downstream consumer is mono. |
| `echoCancellation` | `true` (off with experimental barge-in) | Needs a render reference to work — see **Output**. Settings → Voice → "Interrupt replies" turns it off (`MicSource.setEchoCancellation`, stream rebuilt): Chrome's double-talk suppression smeared a wake word spoken over or just after a reply so the keyword spotter never matched it (2026-12-01 trace). That mode assumes the array's hardware AEC, which needs the speakers on the array's jack; on the interim DP wiring the reply is heard raw by the mic. |
| `noiseSuppression` | `false` | It dug the quiet tail of a sentence below the endpointer's gate and truncated commands (`voice-support-plan.md`, tenth run). |
| `autoGainControl` | `false` | It is a *second, automatic* gain. It would fight the fixed one and flatten the dynamic range the endpointer reads. |

## Input device selection

## The kiosk's audio hardware

- **Microphone and speaker path: a Seeed reSpeaker XVF3800 circular array**
  (USB-C, directly into `sartra-server`). Windows sees it as "Echo Cancelling
  Speakerphone (reSpeaker XVF3800 4-Mic Array)" for both capture and render
  (firmware `v2.1.1_16k6ch` since 2026-12-05; before that the shipped "Flex …
  C16K6Ch" v1.0.0 build).
  It beamforms and cancels echo on the device, using what is played *through it*
  as the echo reference.
- **The XVF3800's headphone jack feeds the monitor's speakers.** So the appliance
  plays to the XVF3800's render endpoint, never straight to the monitor's own
  HDMI/DP audio: that keeps the array's echo reference identical to what the room
  hears.
- **No daemons, no virtual cables.** Nothing runs alongside the browser to carry
  audio: no feeder, no gate daemon, no VB-CABLE. The HK Invoke far-field
  mic/speaker this replaced (bridged in over VB-CABLE by the `ReInvoke2026` feeder)
  is **retired** (2026-11): its scheduled tasks on the kiosk are disabled, and its
  integration code stays in the repo inert (every Invoke setting defaults off). The
  VB-CABLE driver may still be installed; nothing selects it.
- **As of 2026-12-05 a small test speaker is on the array's jack** (the array's AEC
  converges with it; see the routing and gain notes below), and Settings → Speaker is
  back on Automatic. The note below describes the earlier DP wiring and applies again
  only if the speakers go back on DP.
- **Interim wiring (2026-11-30): the monitor's speakers are driven directly over
  DP, not through the array's jack.** The array therefore has no echo reference and
  its on-device AEC does nothing; Chrome's loopback AEC is the only echo canceller.
  Settings → Speaker must name the DP output explicitly — "Automatic" prefers the
  XVF3800 render endpoint, whose jack is unconnected — and the Windows default
  output is that same dead jack.
- **Windows settings per endpoint (mmsys.cpl), re-check after any reflash.** A
  reflash that changes the USB identity makes Windows create *new* capture and render
  endpoints with default settings (2026-12-05):
  - **Audio enhancements off** on both of the array's endpoints (Properties →
    Advanced). With them on, the shared-mode stream the browser gets came through
    20–40 dB down and wake fired, but every turn was silent to the voice provider.
  - **Default recording device:** make it the array. The leftover VB-CABLE was the
    Windows default, and `"communications"` / `"default"` alias requests landed on it.
    "Automatic" (`audioInput.ts`) now skips the aliases and steps off a VB-CABLE
    default, but a correct Windows default removes the trap entirely.
- Browser `echoCancellation` is still requested on top of the device's own AEC.
  If replies clip the start of a barge-in or sound pumped, try it off before
  touching gain.

### The array's own configuration (on the device, not in this repo)

The XVF3800 has its own DSP and gain stages, set over USB control with Seeed's
host tool (`python_control/xvf_host.py` in
`respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY`; the v2.1.1 firmware is PID `0x001A`,
the tool's default; the original Flex build was `0x001E`). Values
are saved to the array's flash with `SAVE_CONFIGURATION 1` and survive a power
cycle, and survived the 2026-12-05 reflash; `CLEAR_CONFIGURATION 1` + reboot restores factory.
The USB control interface is single-owner: while the backend's telemetry
(`xvf_telemetry.py`) holds it, `xvf_host.py` and `dfu-util` get "Access denied" —
stop uvicorn first.

- **Every USB capture channel must carry the ASR beam.** The 6-channel firmware sends
  the two configured outputs (L, R) plus four channels that default to the **raw,
  unprocessed mics**. The browser cannot pick a channel: Windows/Edge give a page at
  most two channels, already mixed down from all six. With the factory routing, the
  kiosk heard the beam *averaged with the raw mics*. During a reply the raw echo
  dominated, which made barge-in nearly impossible, and every wake score, level and
  capture before 2026-12-05 was taken on that mix (diagnosed by fitting kiosk wake
  clips against a direct 6-channel recording: about 0.5 × each channel, 96–99%
  explained). So the routing is: `AUDIO_MGR_OP_L 7 3`, `AUDIO_MGR_OP_R 7 3`, and
  `AUDIO_MGR_OP_CH3`…`CH6 7 3` (the CH3–6 commands need firmware v2.1.0 or later;
  the v1.0.0 Flex build refused them). To record raw mics for analysis, route
  CH3–6 back temporarily (factory: `0 0`, `0 1`, `1 2`, `1 3`), record directly
  (not through the browser), then restore `7 3`. **Rollback:** reflash with
  `dfu-util -R -e -a 1 -D <image>` (images are in Seeed's repo under
  `xmos_firmwares/usb/`).
- **Capture the ASR beam, not the communications beam.** The communications output
  (`8 0`, the factory L) is the call-oriented channel: AEC + beamformer +
  post-processing (AGC, noise suppression, limiter, echo suppression). The ASR
  output (`7 3`) is the auto-selected beam after AEC, with no post-processing. On the
  communications channel, wake words were missed and transcripts garbled; on the ASR
  beam, far-field transcripts came back clean (measured 2026-12-01, through the
  mix above). The communications channel's echo suppression mutes the whole channel
  while a reply plays, so it is no route to barge-in either (2026-12-05 trial).
- **Level is set on the device, ahead of the 16-bit USB stream:**
  `AUDIO_MGR_MIC_GAIN 90` (factory on this unit: 10; Seeed's own tuning uses 90)
  and `AEC_ASROUTGAIN 1`. At gain 5, speech at ~12 ft peaked 0.34–0.41, but close-range speech clipped and no clipped wake phrase was ever recognised (2026-12-01 trace: 0 of 8), so it was lowered to 3 (−4.4 dB).
  **Since all six channels carry the beam (2026-12-05), the browser gets about 3× the
  device level** (+9.2 to +9.8 dB measured, Edge vs a direct recording at the same moment):
  the down-mix weights each channel about 0.5. So `ASROUTGAIN` went 3 → 1 to keep the
  browser level, and every threshold tuned against it, where it was. At 3 the kiosk
  clipped (`peak: 1`), and transcription and endpointing degraded. Change the channel
  routing and this gain together.
  `MIC_INPUT_GAIN_DB` stays `0`, so this is still one gain in the chain, just
  upstream of the browser.
- The `PP_*` AGC / noise-suppression parameters act only on the communications
  channel and are left at factory (`PP_AGCONOFF 1`, `PP_MIN_NS 0.15`). Re-tune
  them only if that channel is ever captured again.
- With the level now supplied in hardware, `LEVEL_REFERENCE_GAIN_DB` is **0**
  (was 20, for the Invoke feed's +20 dB software boost). At 20, quiet room tone
  read 10× too loud, cleared the "still talking" gate, and any turn the provider
  VAD did not end ran to `MAX_LISTEN_MS` (2026-12-01). Raw XVF3800 levels: quiet
  room 0.003–0.006, a dishwasher ~0.02, speech 0.05–0.2 — where the old feed sat
  after its boost, so the existing thresholds apply unchanged.

## Input device selection

The kiosk box can have more than one audio input — the XVF3800, a webcam mic, a
leftover VB-CABLE "CABLE Output". `useAudioInput`
(`frontend/src/voice/useAudioInput.ts`) owns the choice of which one the single
`MicSource` stream opens; `voice/audioInput.ts` holds the pure logic.

- **The choice is per-browser**, stored in `localStorage['mission-control.audio-input']`
  as `"auto"` or `{deviceId,label}` — a property of the machine, exactly like the
  wake-word on/off switch. There is no backend setting.
- **`auto` (the default) prefers the XVF3800** when `enumerateDevices()`
  reports it, matched by label (`isArrayMicLabel`: "XVF3800" / "reSpeaker"), and
  otherwise lets the OS pick. It never selects a VB-CABLE input. Because the match
  is on the label, and labels are only readable once the page has held a mic
  grant, a cold boot opens the OS default for the first stream and then
  re-acquires onto the XVF3800 within that first stream cycle. Setting the
  XVF3800 as the Windows default recording device avoids even that. On a
  kiosk that runs continuously this settles in the first minute.
- **An explicit pick is requested strictly** (`deviceId: { exact }`): if that
  device is absent the capture fails with a mic error rather than silently
  recording a different microphone. `auto`'s XVF3800 preference is best-effort
  (`{ ideal }`). Selection resolves by id first, then by remembered label
  (deviceIds rotate when the mic permission is reset or the device is replugged).
- **`MicSource.setInputDeviceId()` is the only path** from the choice to
  `getUserMedia`, mirroring how `setInputGainDb()` is the only path for gain.
  Changing it while a stream is live tears the stream down and rebuilds it under
  the same listeners; `[voice] mic stream acquired` logs the requested vs. bound
  device so a kiosk operator can confirm what is actually being captured.
- **Settings → Microphone** lists the inputs and the Automatic option (shown when
  voice or wake word is available). No UI when `enumerateDevices` is unavailable.

## Gain: the one knob, and what must not compete with it

`MISSION_CONTROL_MIC_INPUT_GAIN_DB` -> `VoiceConfig.mic_input_gain_db` on
`GET /api/voice/config` -> `useVoiceConfig` -> `micSource.setInputGainDb()` ->
`InputGain`. That is the whole path, and it is the only one. Decibels, converted
as `10^(dB/20)`; `0` disables the stage; validated to −30…+40 dB.

The default is `0` — the stage is off. The kiosk captures through a hardware
microphone path that delivers adequate level on its own, so a software boost is
opt-in per install rather than something every deployment carries. The stage,
its diagnostics, and the threshold decoupling below all stay in place for the
installs that do need it.

Four mechanisms could plausibly change capture level. Only the first is allowed
to, and the other three are held off explicitly:

| Mechanism | Status | How it is held off |
| --- | --- | --- |
| `InputGain` (this one) | **the knob** | Applied once, in `MicSource`, before fan-out. |
| Browser auto-gain-control | disabled | `autoGainControl: false` in the capture constraints. |
| Per-consumer scaling | forbidden | `pcm.ts` does format and rate only, never amplitude. The wake detector, the downsamplers and the provider adapters never touch sample values. |
| Client level thresholds | decoupled | See below. |

### Why the thresholds had to be decoupled

`useVoiceSession`'s end-of-speech backstop compares mic RMS against absolute
numbers (`SPEECH_RMS`, `SPEECH_RMS_FLOOR`, `SPEECH_LEVEL_CEILING`) that were
measured on real kiosk audio. Those measurements were taken *after* the gain
stage. So raising the gain to rescue a quiet microphone also scaled everything
the endpointer sees: room noise starts arming "someone is speaking", and the
relative gate for the quiet tail of a sentence moves with it. One knob, two
effects, one of them undocumented — that is the competition this document exists
to remove.

The fix is `LEVEL_REFERENCE_GAIN_DB` (`gain.ts`). Thresholds are *stated* at that
reference gain, and `MicCapture` normalises the level it reports back to it
(`atReferenceGain(rms, micSource.inputGainLinear)`) before `useVoiceSession` sees
it. Turning the gain knob now changes what the recogniser hears and nothing else.

Two consequences worth knowing:

- The thresholds are properties of the room and the microphone. Re-measure them
  from a capture recorded **at the reference gain**; do not nudge them to
  compensate for a gain change.
- Changing `LEVEL_REFERENCE_GAIN_DB` invalidates all of them at once — unless
  the microphone path changed underneath it by the same amount, which is what
  moved it from 20 to 0 for the XVF3800 (see **The array's own configuration**).

### The end-of-speech gate adapts to a noisy far-field feed

`SPEECH_RMS_FLOOR` is an absolute "below this is never speech" floor, and it
assumes the room goes quieter than a voice between phrases. The kiosk's former
VB-CABLE feed from the Invoke far-field mic did not — its noise floor sat around
0.015–0.02 RMS (the same fact that drove `WAKE_CONTENT_RMS` on the wake path). So
once speech had been heard the "still talking?" gate never fell back under the
incoming level, the silence clock was refreshed every frame, and a turn only ever
ended at `MAX_LISTEN_MS` — the "spoken input sits unfinalized for up to 15 s,
worst on the VB-CABLE input" symptom.

`useVoiceSession` now samples the room's own noise floor from the quiet *before*
the first speech of a turn (per-frame minimum, post-AEC-settle, only frames below
`NOISE_FLOOR_SAMPLE_CEILING` so an eager talker's first word can't seed it) and
lifts both the first-arm gate and the end-of-speech floor to
`NOISE_FLOOR_MULT` × that, capped at `NOISE_FLOOR_CEILING`. A clean mic, or a
turn begun with no leading pause, is unchanged — the sample stays unset and the
absolute floors apply as before.

**Loud but steady rooms** (2026-12-02: a ceiling pipe filling a tub, ~0.031 RMS,
steady to a few percent) sat above both caps, so every frame read as "still
talking" and three wake turns ran the full `MAX_LISTEN_MS`; the provider VAD did
not end them either. Any stretch of `STEADY_NOISE_FRAMES` frames within
`STEADY_NOISE_RATIO` (max/min), at or under `STEADY_NOISE_MAX`, is now trusted as
the room's floor at any level, and the end-of-speech gate sits at
`STEADY_NOISE_MULT` (1.25) × it — tight, because speech over that pipe peaked only
4–6 dB above it. If nothing louder than that steady level had been heard yet, the
"spoke" flag the noise armed is cleared, so the turn waits for the person. Expect
the same for laundry, a dishwasher nearby or a range hood. It is a floor, not a full VAD: a room whose
noise reaches a speaking level is past what this or any single-mic gate can
separate. (With the XVF3800's on-device beamforming and noise handling the
sampled floor is expected to sit well below the Invoke's; the adaptation stays as
a safety net and costs nothing on a clean feed.)

### What the gain still legitimately affects

Not everything can be normalised away, and these are expected to need a re-check
after a large gain change:

- **Wake-word scores.** openWakeWord's mel features are level-dependent, and a
  gain high enough to clip degrades them. Re-check
  `MISSION_CONTROL_WAKE_WORD_THRESHOLD` against the throttled
  `[wake] peak score` console line.
- **Provider-side VAD and ASR.** That is the point of the knob.
- **Debug captures.** `voiceDebugRecorder` records the provider input, i.e.
  post-gain audio. A capture that sounds clipped *is* what the model got.

### Tuning it

Watch the throttled `[voice] mic input level` line (every 2 s; silence the whole
voice trace with `localStorage['voice.trace'] = 'off'`). Aim for a speech `peak`
of roughly 0.3–0.7 with `clipPct` at 0. `peak` is measured pre-saturation, so a
value above 1 tells you how far over you are. `micSource.inputGainStats()`
returns the same numbers on demand.

## Output

Three things make sound: the assistant's reply, the "I'm listening" cue, and the
timer chime. All three render through `createEchoCancelledOutput()`.

Chromium's `getUserMedia({ echoCancellation: true })` only cancels audio it
considers a *remote* stream — the render side of a WebRTC call. Anything played
through a plain `AudioContext` destination is never in the AEC reference, so with
the mic and speakers a foot apart on a wall panel, the appliance hears itself at
full level. `aecPlayback.ts` implements the documented loopback workaround:
render into a `MediaStreamAudioDestinationNode`, pipe it through a local
`RTCPeerConnection` pair, play the far end through an `<audio>` element (kept
attached to the document, hidden — a detached WebRTC playout element is not
reliably routed on Windows Chrome and does not honour `setSinkId`).

**The loopback must never be a single point of silence.** It degrades to
`context.destination` where `RTCPeerConnection` is unavailable (jsdom, a
locked-down runtime), *and also* when the loopback negotiates but its ICE never
reaches `connected` within `LOOPBACK_CONNECT_TIMEOUT_MS`, or later fails — seen
on kiosks where mDNS candidate resolution is blocked, where the far-end `<audio>`
then plays a track carrying no media and every kiosk sound goes silent with no
error. On that fallback AEC is lost but the appliance stays audible, and the
selected output device is still honoured through `AudioContext.setSinkId`
(Chrome 110+) since the `<audio>` element is gone.

Echo cancellation is a whole-appliance requirement, not a voice-module one: the
timer chime rings *while* someone says "Mission Control, stop the timer", so
`timers/chime.ts` uses the same bus even though it has nothing to do with voice.

There are two audio contexts on the output side (`AudioSink`'s and
`AlarmChime`'s) because the chime must work with voice switched off entirely.
Each builds its own loopback; both are in the AEC reference.

The "I'm listening" cue plays post-connect for a **push-to-talk** turn only. A
**wake** turn is acknowledged visually (the "● Listening" overlay, shown from the
moment of detection) and plays no cue — a barrelled "Mission Control, what's
tomorrow?" would otherwise get a tone landing mid-command, seconds in
(`useVoiceSession.ts`, `docs/voice-activation-ux-mvp.md`). An audible
at-detection ack for the pause-first style is a parked follow-up
(`docs/voice-activation-ux-plan.md` §B).

Playback rate comes from the provider (`outputSampleRate`), not from a constant.
`AudioSink` schedules each decoded chunk contiguously off a cursor as it arrives;
there is no jitter buffer (removed — it caused audible clicks), so a stream that
arrives slower than real time leaves a gap and logs an underrun.

## Output device selection

The appliance's own sounds — the assistant reply, the listening cue, the timer
chime — go to the **XVF3800's render endpoint** on the kiosk (its headphone jack
feeds the monitor's speakers; see **The kiosk's audio hardware**). In general they
can go to the system default speaker, a specific local output device, or a
recovered HK Invoke over Wi-Fi. The Invoke is **retired** (2026-11) —
`invoke_speaker_host` is empty by default and the picker only offers it when a
host is explicitly configured. `voice/audioOutput.ts` +
`voice/useAudioOutput.ts` are the mirror of the input pair; the choice is
per-browser (a property of the machine, like the microphone choice), stored under
`localStorage['mission-control.audio-output']` as `"auto"` (default),
`{deviceId,label}`, or `"invoke"`. There is no backend setting — the backend only
reports whether an Invoke host is configured (`invoke_speaker_configured` on
`GET /api/voice/config`). `useAudioOutput` routes a device pick to
`voice/outputSink.ts` and an `invoke` pick to `voice/speakerOut.ts`.

### A local speaker (`setSinkId`)

The loopback's far end is a bare `<audio>` element. Chromium routes a
peer-connection `<audio>` with no explicit sink to the output endpoint *paired
with the active capture device* (same `groupId`) — not the system default. When
the capture device has no real speaker behind it (historically a VB-CABLE input,
whose paired endpoint is the cable's own *output*) every reply, cue and chime
disappears, so the sink is always set explicitly.

`voice/outputSink.ts` holds the chosen sink id and `aecPlayback.ts` calls
`element.setSinkId()` with it (re-applied on change). An explicit `setSinkId` —
`''` (system default) included — overrides the pairing. `auto` (the default)
prefers the XVF3800 render endpoint (by label, skipping Chromium's `default` /
`communications` aliases); without one it is the system default output stated
explicitly, stepping off a default that is itself a VB-CABLE endpoint. `setSinkId` is unavailable in jsdom and Safari; there
a device selection is inert and playout follows the default.

### The Invoke over Wi-Fi (`"invoke"`)

> **Status: retired (2026-11).** The kiosk's audio is the XVF3800 (see **The
> kiosk's audio hardware**); the Invoke's scheduled tasks on the kiosk are
> disabled. Kept as the record of the integration, which stays in the code
> inert. (Before that it was on hold from 2026-09, with output over Bluetooth.)
> `invoke_speaker_host` is empty by default; the on-device
> `invoke_speaker_daemon.sh` is started **only** by an explicit
> `invokectl speaker-daemon up` (the ReInvoke2026 host-side watcher no longer
> reconciles it). The code below is retained and still accurate for if the path
> is re-enabled; the MC frontend keeps the picker option.

`createEchoCancelledOutput(context, tap?)` is the one place both output contexts
pass through, so the `tap` forks the bus there: `AudioSink` and `AlarmChime` each
attach a tap, `speakerOut.ts` sums them (`speakerMix.ts`), packs the sum to
PCM16, and sends it as binary frames on `WS /api/voice/speaker`. The backend
(`app/voice/speaker.py`) re-encodes each frame to the ReInvoke2026 Phase-1b wire
codec (`MISSION_CONTROL_INVOKE_SPEAKER_CODEC` — `s16` S16LE/48k/2ch by default,
or `g711u` / `raw`; there is **no handshake** on the port, so this MUST equal the
daemon's `SPK_CODEC`, `invokectl`'s `speaker_codec`, and the feeder's `--codec`
or playback is garbled and slowed) and forwards it over TCP to the
`invoke_speaker_daemon.sh` receiver on the device (separate `ReInvoke2026` repo,
`output/`). **No OS-wide virtual audio device, no separate feeder
process** — MC generates its own output and already bridges browser sockets to
that box (see `app/voice/wake_invoke.py`). The host falls back to
`MISSION_CONTROL_WAKE_WORD_INVOKE_GATE_HOST`; Settings hides the option until one
is set.

- **The stream to the device is continuous, silence included.** Each
  `pcm-speaker-tap-worklet.js` advances its batch by one render quantum on
  *every* `process()` call — real samples when the bus is producing, zeros when
  it is idle. `process()` runs once per 128-sample quantum at exactly real time,
  so a gap in the reply audio lands as real silence *at the quantum it occupies*.
  This is the only correct layer for the fill: the render thread is the one clock
  synchronous with the audio. A wall-clock pacer downstream cannot tell a genuine
  end-of-utterance gap from reply audio arriving a beat late, so it pads the
  latter too and permanently shoves the pending audio back — that is the "plays a
  segment, then an equal gap of silence, then the next segment" stretch.
- **`SpeakerMixer.available()` sums on the furthest writer, never the slowest.**
  Both output contexts (`AudioSink`, `AlarmChime`) have their own `AudioContext`
  and each feeds continuous silence; gating the send rate on
  `min(writeAbs)` pinned it to whichever context's crystal ran behind (and
  stalled entirely if one context suspended). `maxWrittenAbs - readAbs` follows
  the live context; a lagging or frozen second writer is harmless — `write()`
  clamps it back to `readAbs` when it resumes.
- **The local playout is muted only while the Invoke path is carrying audio
  cleanly** (`onRouted` sets a post-tap gain to 0): the socket is open, the
  backend confirms `link:"up"`, *and* the last status frame showed no new
  `sheds` / `reconnects`. A link that is up but dropping frames (the classic
  slow-and-choppy failure) keeps the assistant **and** the timer chime audible on
  the screen instead of replacing them with broken Invoke audio. The bridge
  reports a shed immediately rather than on the 5 s status tick, so the un-mute is
  prompt. The assistant is not heard from both the screen and the Invoke ~0.5 s
  apart; a dropped or unhealthy link un-mutes until it settles.
- **Echo is handled on the device.** The daemon plays through the stock `music`
  ALSA route, leaving the SHARC DSP running, so its hardware AEC uses the played
  audio as the echo reference — the assistant's own speech does not loop into the
  `dsp_mic` capture that VB-CABLE carries back. The browser-side loopback AEC is
  redundant for this path (nothing plays locally) but stays wired for the other
  choices.
- **Clock drift** (browser render clock vs. the Invoke DAC, ~30 ppm) is corrected
  open-loop by `MISSION_CONTROL_INVOKE_SPEAKER_DRIFT_PPM` (default 0), applied in
  the backend bridge as a periodic single-sample slip. Residual drift is an
  occasional inaudible slip absorbed by the device-side buffer. A closed loop
  would need device buffer telemetry — not built.

## Where audio settings live

**Backend, `MISSION_CONTROL_*` (`app/config.py`, documented in `.env.example`).**
Runtime configuration; the kiosk reads what it needs from `GET /api/voice/config`
and `GET /api/voice/wake-config`.

| Setting | Default | Owns |
| --- | --- | --- |
| `MIC_INPUT_GAIN_DB` | `0` | Software capture gain, whole pipeline. `0` = off (default); the hardware mic path carries the level. |
| `WAKE_WORD_THRESHOLD` | `0.3` | Wake score to fire at. Level-dependent. |
| `WAKE_WORD_COOLDOWN_MS` | `2000` | Suppression after a fire. |
| `WAKE_WORD_ENABLED` / `_PHRASE` / `_MODEL_PATH` / `_MODELS_BASE_URL` | off | Wake activation and its model assets. |
| `VOICE_MANUAL_ACTIVITY` | `false` | Gemini only: hybrid vs fully manual turn boundaries. |
| `VOICE_PREFIX_PADDING_MS` / `VOICE_SILENCE_DURATION_MS` | `100` / `250` | Gemini service-VAD endpointing (ignored when manual). |
| `GEMINI_VOICE`, `AZURE_*_VOICE` | — | Reply timbre, per provider. |
| `VOICE_DEBUG_CAPTURE_ENABLED` / `_DIR` / `_KEEP` | on / `voice-captures` / `10` | On-disk WAV captures of provider input. |
| `VOICE_TRACE_FILE` | `voice-trace.log` | Rotating copy of the voice trace, including one `wake relay: burst …` line per sound burst the Azure keyword spotter heard (peak, RMS, floor, `wake=YES/no`). Read this to diagnose missed wake words. |
| `TIMER_ALARM_MAX_RING_SECONDS` | `300` | How long the chime loops. |
| `INVOKE_SPEAKER_HOST` / `_AUDIO_PORT` | `""` / `5006` | Wi-Fi speaker output target. **Invoke retired (2026-11) — leave empty.** Empty ⇒ falls back to `WAKE_WORD_INVOKE_GATE_HOST`; still empty ⇒ Settings omits the "Invoke (Wi-Fi)" speaker option. Setting it also needs a manual `invokectl speaker-daemon up`. |
| `INVOKE_SPEAKER_DRIFT_PPM` | `0` | Open-loop drift slip for the speaker stream (positive ⇒ the Invoke DAC runs fast). |
| `INVOKE_SPEAKER_CODEC` | `s16` | ReInvoke2026 Phase-1b wire codec on `:5006`: `s16` (S16LE/48k/2ch, half the bytes) / `g711u` (µ-law) / `raw` (S32LE). No handshake — MUST equal the daemon's `SPK_CODEC`, `invokectl`'s `speaker_codec`, and the feeder's `--codec`, or playback is slow and garbled. |

The Azure relay's own VAD settings (`semantic_vad`, `azure_semantic_vad` with
`silence_duration_ms: 500`, 24 kHz PCM in and out) are pinned in
`app/voice/relay.py` rather than exposed — they are part of that provider's
session contract, not a household setting.

**Frontend constants.** Tuned against measurements, not meant to be configured
per install. Change them with a capture in hand.

| Where | Constants |
| --- | --- |
| `voice/gain.ts` | `DEFAULT_INPUT_GAIN_DB` (fallback when the backend is unreachable — keep in step with `config.py`), `LEVEL_REFERENCE_GAIN_DB` |
| `voice/useVoiceSession.ts` | `SPEECH_RMS`, `SPEECH_LEVEL_FRACTION`, `SPEECH_RMS_FLOOR`, `SPEECH_LEVEL_CEILING`, `NOISE_FLOOR_MULT`, `NOISE_FLOOR_CEILING`, `NOISE_FLOOR_SAMPLE_CEILING`, `STEADY_NOISE_RATIO`, `STEADY_NOISE_FRAMES`, `STEADY_NOISE_MAX`, `STEADY_NOISE_MULT`, `SILENCE_HOLD_MS`, `SERVER_VAD_BACKSTOP_MS`, `MIN_LISTEN_MS`, `MAX_LISTEN_MS`, `NO_SPEECH_TIMEOUT_MS`, `AEC_SETTLE_MS`, `PLAYOUT_GRACE_MS`, `RESPONSE_TIMEOUT_MS` |
| `voice/audio.ts` | default capture / playback rates, `GAIN_LOG_INTERVAL_MS`, sink lead and cue tone |
| `voice/speakerOut.ts` | `MAX_BUFFERED_BYTES` (WS stall threshold), `MAX_SEND_SAMPLES`, reconnect backoff |
| `voice/speakerMix.ts` | ring seconds (how far a fast tap may run ahead) |
| `voice/wake/openWakeWord.ts` | `OWW` model geometry, `PREROLL_SECONDS` |
| `voice/debugRecorder.ts` | ring capacity, `MAX_CAPTURE_SECONDS` |
| `timers/chime.ts` | repeat intervals, partials and levels |

**Per-browser `localStorage` switches.** Diagnostics and personal preference; no
kiosk UI, by design.

| Key | Effect |
| --- | --- |
| `voice.trace` = `off` | Silences the voice timeline **and** the mic input-level line. |
| `voice.cue` = `off` | No "I'm listening" tone. |
| `voice.debug.capture` = `off` | Stop retaining/uploading turn audio. |
| `voice.debug.count` | In-browser capture ring size (default 10). |
| `wake.debug` = `off` | Silences the wake peak-score line. |
| `mission-control.wake-word` | The user's wake-word on/off choice. |
| `mission-control.audio-input` | The microphone device choice: `"auto"` (default, prefers the XVF3800) or `{deviceId,label}`. See **Input device selection**. |
| `mission-control.audio-output` | The speaker choice: `"auto"` (default, prefers the XVF3800; else the system default, avoiding a VB-CABLE default), `{deviceId,label}`, or `"invoke"` (stream to the Invoke over Wi-Fi). See **Output device selection**. |

## Diagnosing missed wake words (azure provider)

The Azure keyword recogniser gives no score, so a miss is diagnosed from
`backend/voice-trace.log` (`MISSION_CONTROL_VOICE_TRACE_FILE`) and the WAV
captures in `backend/voice-captures/` (one per turn that opened):

| Trace pattern | Means |
| --- | --- |
| `recogniser armed` once, then hours of `burst …` lines | Healthy: one relay session per page load. |
| `armed` → `client disconnected (code 1005)` → `closed after 0.1s`, repeating every ~30 s | The page opens the socket and then drops it, then backs off (`useWakeWord`, 30 s cap); wake is effectively off. Seen when the kiosk page's dev server was down or on the wrong port, so the page could not reload cleanly. Check that Vite is on **5173** (the kiosk's URL) before anything else. |
| `burst 1–2s peak≥0.2 … wake=no` at a time someone said the phrase | Heard at a good level and not matched: the keyword model's sensitivity (the basic/medium `.table`), not the audio path. |
| `burst … peak<0.1 … wake=no` | Too quiet at the spotter: distance or device gain (see **The array's own configuration**). |
| No burst, inside a `suspended (voice turn)` … `resumed after N s` pair | Spoken while the previous turn (including its reply playout) was still running: the recogniser is deliberately not fed. The browser also drops detections for `WAKE_WORD_COOLDOWN_MS` after each resume. |
| No burst at all, relay up and not suspended | The audio never arrived (check the session lines above). |
| `mic: acquired {…}` / `mic: released` / `mic: levels {…}` | One per kiosk mic-stream open (device label, granted `echoCancellation` / `sampleRate` / `channelCount` vs. the requested ones, `bargeIn`), close, and a once-a-minute peak / clip % summary. Compare two page loads that behaved differently line by line. |
| `burst 10.0s` lines back to back | Continuous background (TV, audiobook); the floor in the next short burst shows how loud. |

A detection logs `keyword recognised` and marks its burst `wake=YES`.

openWakeWord candidates (wake cascade stage 1, `docs/wake-word-cascade-plan.md`):
every score episode peaking at or above `MISSION_CONTROL_WAKE_CANDIDATE_THRESHOLD`
(default 0.3) logs `wake: candidate … peak=… fired=YES|no`, fired or not. To collect
them for labelling, set `MISSION_CONTROL_WAKE_CANDIDATE_CAPTURE_UNTIL` to a local
time a day or two out: until then each candidate's last ~2.5 s is saved to
`backend/wake-captures/<stamp>-<peak×100>-fired|cand.wav`, newest 500 kept, never
while privacy mode is on. It is room audio on disk: clear the setting and delete the
folder after. (The Azure relay's burst capture this replaced is gone; its burst
level lines remain.)

With `MISSION_CONTROL_WAKE_GATE_ENABLED` (plus the XVF3800 telemetry), every fire
first asks `POST /api/voice/wake/verdict` and logs `wake: verdict decision=…`: a
`reject` never opens a turn, and a `hold` opens one whose reply needs a "…control"
transcript. A barge-in fire (over a reply, with "Interrupt replies" on) **silences the
reply immediately, before the verdict**, so the kiosk's own audio can reach only the
pre-roll; the gate then judges it like any other fire. The array's AEC never converges
here, so the kiosk can wake itself; the speaker-sector reject is the guard. Details
and the fitted thresholds: `docs/wake-word-cascade-plan.md` → "Interim gate". A failed
turn does not keep wake deaf: the error card stays up, but the detector is live and
the next wake phrase dismisses it and starts a turn.

## Module map

| File | Responsibility |
| --- | --- |
| `voice/audio.ts` | `MicSource` (the one device + the one gain stage), `MicCapture` (per-turn adapter), `AudioSink` (the output bus) |
| `voice/audioInput.ts` | Pure microphone-choice logic: XVF3800 / VB-CABLE label detection, the persisted selection, resolve-to-`getUserMedia` |
| `voice/useAudioInput.ts` | Enumerates inputs, keeps the list fresh, pushes the resolved device to `MicSource` |
| `voice/gain.ts` | `InputGain`, `dbToLinear`, `atReferenceGain`, the reference gain |
| `voice/pcm.ts` | Format and rate conversion only — PCM16 to/from Float32, downsample, resample, WAV. No gain, no device, no rate assumptions |
| `voice/aecPlayback.ts` | The echo-cancelled output bus; `setSinkId` on the playout element; the network-speaker tap fork + local mute |
| `voice/outputSink.ts` | The one owner of the output sink id; notifies live playout elements |
| `voice/audioOutput.ts` | Pure speaker-choice logic: the persisted selection (`auto` / device / `invoke`), resolve-to-`setSinkId`, XVF3800 preference, VB-CABLE avoidance |
| `voice/useAudioOutput.ts` | Enumerates outputs, keeps the list fresh; pushes a device pick to `outputSink` and an `invoke` pick to `speakerOut` |
| `voice/speakerOut.ts` | `SpeakerOut`: the `WS /api/voice/speaker` client, tap fan-in, local-mute signal |
| `voice/speakerMix.ts` | `SpeakerMixer`: sums the output-context taps into one mono 48 kHz PCM16 stream |
| `voice/pcm-capture-worklet.js` | Native-rate batching off the audio thread |
| `voice/pcm-speaker-tap-worklet.js` | Same, tapping the output bus for the network speaker |
| `voice/wake/ringBuffer.ts` | Wake pre-roll retention; named wrappers over `pcm.ts` |
| `voice/debugRecorder.ts` | Retains and uploads exactly what reached the provider |
| `timers/chime.ts` | Timer alarm, on the shared output bus |

## Rules for changes

- Adding a consumer of microphone audio means subscribing to `micSource`. Never
  a second `getUserMedia`.
- Changing which device is captured means `micSource.setInputDeviceId()` (driven
  by `useAudioInput`). Never a `deviceId` constraint anywhere else.
- Changing which speaker is played to means `setOutputSinkId()` (driven by
  `useAudioOutput`). Never a `setSinkId` call anywhere else.
- Anything that scales samples belongs in `gain.ts`, or it does not belong.
- Anything that converts format or rate belongs in `pcm.ts`, or it is a duplicate.
- Anything that makes sound connects to the echo-cancelled output — which is
  also what reaches the Wi-Fi speaker. A new output context means a new
  `speakerOut.createTap()` beside its `createEchoCancelledOutput()` call.
- A new absolute level threshold must say what gain it was measured at, and read
  a level normalised to `LEVEL_REFERENCE_GAIN_DB`.
- Changing `MISSION_CONTROL_MIC_INPUT_GAIN_DB`'s default means changing
  `DEFAULT_INPUT_GAIN_DB` and `.env.example` in the same commit.

## Known gaps

- **AEC phase 2 is not built.** The loopback trick covers audio *this page*
  plays. Audio from other processes on the kiosk box (a debug WAV in a media
  player, Windows sounds) is still uncancelled. The plan is a Windows audio
  worker capturing mic + WASAPI render loopback as the reference over
  `WS /api/voice/capture`, with `MISSION_CONTROL_VOICE_AEC_ENABLED` as the off
  switch for a hardware-AEC microphone. Neither the worker nor that setting
  exists yet. With the XVF3800 this gap largely closes on its own: anything
  Windows plays *through the array* is its echo reference, whichever process
  played it — only audio sent to a different output escapes it.
- **The wake model's ONNX feature maths is unvalidated on hardware.** See
  `wake-word-plan.md`.
- **No automated acoustic test.** Everything above is unit-tested at the seams
  (gain maths, rate conversion, endpointing decisions from synthetic levels), but
  the real round-trip is verified by hand on the kiosk.
- **Wi-Fi speaker drift correction is open-loop.** The bridge slips whole samples
  at a configured ppm; there is no closed loop off device buffer telemetry, so a
  wrong `INVOKE_SPEAKER_DRIFT_PPM` still drifts (slowly). The tap is also summed
  per-block with a linear resampler for the rare non-48 kHz output context, which
  can add faint artefacts there — 48 kHz hardware (the norm) is a clean
  pass-through.
- **This path is retired (2026-11; on hold since 2026-09).** The remaining
  reliability items below were not worth chasing further; the kiosk moved to the
  XVF3800. Kept here as
  the record if it is ever picked back up.
- **The MC → daemon speaker path is hardware-proven end to end** as of
  2026-09-09: `s16` on every end (MC `INVOKE_SPEAKER_CODEC`, `invokectl`
  `speaker_codec`, the daemon's `SPK_CODEC`), continuous worklet fill, and the
  furthest-writer `available()` — the Invoke plays assistant replies at the right
  speed and timing. Earlier failures for the record: a codec mismatch (MC `s16`
  against a pre-Phase-1b daemon that only decodes `raw` S32LE) is the classic
  ~½-speed-and-distorted symptom and is **not** cleared by a daemon restart
  unless the codec is actually realigned; a *different* stretch — a clean segment
  of audio, then a roughly equal gap of silence, then the next segment, very
  regular — was a pacing bug on the MC side (a downstream wall-clock pacer padding
  normal delivery lag; removed). If either recurs, check `sheds` / `reconnects`
  in the Settings panel and whether the mic uplink is contending for the radio.
- **Periodic choppiness is usually the Wi-Fi link, not this code.** On the
  2026-09-09 kiosk runs the reply audio broke up every ~2 minutes in discrete
  bursts. The cause is device-side: the Invoke's vendor `connection-manager`
  fires full-band scans that pull the radio off-channel for ~1–3 s
  (ReInvoke2026 `transport/AMPDU_FIX_PLAN.md` §6.4). The link RSSI/SNR were
  healthy (−58 dBm / ~31 dB), so this is not an RF-margin problem and moving the
  Invoke closer will not fix it — the fix is device-side. **What MC makes
  worse:** `app/voice/speaker.py` currently escalates a transient send stall
  into a full device-socket teardown (`writer` close → the daemon's
  `tcpserversrc` EOFs → `gst` reprime, ~1 s), so a 2 s blackout becomes a ~4 s
  gap. Partial mitigation landed before the path was tabled: `speaker.py` now
  sets aggressive TCP keepalive on the device socket and caps `writer.drain()`
  at `_SEND_STALL_S` (`_enable_keepalive` / `_drain_or_raise`), so a wedged
  half-open socket is caught in ~8 s instead of hanging forever. Not done: a
  stall grace period that rides a ~3 s blackout without tearing down, and a
  deeper device-side jitter buffer so *reply* audio plays through one scan. The
  mic uplink cannot ride forward — that audio is lost during a scan regardless.
- **The device daemon crash-loops for a few seconds on an unlucky start.**
  `output/invoke_speaker_daemon.sh` on GStreamer 1.10.2 sometimes hits a
  `gst_adapter` CRITICAL in the `rndbuffersize` reblock and `alsasink` then
  rejects the stream as "wrong format" (`rc=1`); the 1 s supervisor retry catches
  it. Seen at daemon start, self-heals, benign once prerolled — but worth a fix
  in ReInvoke2026 (`rndbuffersize` is a workaround for that GStreamer having no
  `rawaudioparse`).
