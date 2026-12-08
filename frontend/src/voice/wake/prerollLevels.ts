// Level profile of a wake turn's flushed pre-roll. The pre-roll goes straight to
// the provider and never passes through `useVoiceSession.handleLevel`, so without
// this the mic-RMS endpointer starts every wake turn blind: it cannot tell a
// command spoken during connect from silence, and it samples the room floor
// from live-mic frames that may already be the command.

import { atReferenceGain } from '../gain'
import { LevelHighPass } from '../levelFilter'
import { base64ToPcm16 } from '../pcm'

/** Analysis frame, matching `handleLevel`'s ~100 ms cadence. */
const FRAME_MS = 100
/** "Mission Control" runs ~0.6–0.9 s; frames ending this long before the
 *  keyword's end are taken as pre-keyword room tone. */
export const KEYWORD_SPAN_MS = 1_000

export interface PrerollProfile {
  /** Total duration of the flushed pre-roll. */
  durationMs: number
  /** Per-frame high-passed RMS at the reference gain, as `handleLevel` reads it. */
  frames: number[]
}

export function prerollProfile(chunks: string[], sampleRate: number, gainLinear: number): PrerollProfile {
  const frameLen = Math.max(1, Math.round((sampleRate * FRAME_MS) / 1000))
  const frames: number[] = []
  const highPass = new LevelHighPass(sampleRate)
  let sum = 0
  let count = 0
  let total = 0
  for (const chunk of chunks) {
    let pcm: Int16Array
    try {
      pcm = base64ToPcm16(chunk)
    } catch {
      continue
    }
    total += pcm.length
    for (let i = 0; i < pcm.length; i += 1) {
      const v = highPass.step(pcm[i] / 32768)
      sum += v * v
      count += 1
      if (count === frameLen) {
        frames.push(atReferenceGain(Math.sqrt(sum / count), gainLinear))
        sum = 0
        count = 0
      }
    }
  }
  return { durationMs: (total / sampleRate) * 1000, frames }
}

/** Room tone: the quietest frame that ends before the keyword could have begun
 *  (`Infinity` when the pre-roll does not reach back that far). */
export function roomFloorBefore(profile: PrerollProfile, keywordEndMs: number): number {
  let floor = Infinity
  profile.frames.forEach((rms, i) => {
    if ((i + 1) * FRAME_MS <= keywordEndMs - KEYWORD_SPAN_MS) floor = Math.min(floor, rms)
  })
  return floor
}

/** End offset (ms into the pre-roll) of the last frame past `afterMs` at or
 *  above `bar`, or `null` when nothing after the keyword cleared it. */
export function lastVoicedAfter(profile: PrerollProfile, afterMs: number, bar: number): number | null {
  for (let i = profile.frames.length - 1; i >= 0; i -= 1) {
    if (i * FRAME_MS < afterMs) break
    if (profile.frames[i] >= bar) return (i + 1) * FRAME_MS
  }
  return null
}
