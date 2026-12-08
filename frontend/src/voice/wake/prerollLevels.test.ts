import { describe, expect, it } from 'vitest'

import { floatToPcm16Base64 } from '../pcm'
import { lastVoicedAfter, prerollProfile, roomFloorBefore } from './prerollLevels'

/** A 1 kHz tone (in the speech band, untouched by the level high-pass) whose RMS is `rms`. */
function tone(ms: number, rms: number): string {
  const samples = new Float32Array(Math.round((16_000 * ms) / 1000))
  for (let i = 0; i < samples.length; i += 1) samples[i] = rms * Math.SQRT2 * Math.sin((2 * Math.PI * 1_000 * i) / 16_000)
  return floatToPcm16Base64(samples)
}

describe('prerollProfile', () => {
  // 300 ms room, 900 ms keyword, 300 ms gap, 500 ms command, 200 ms room.
  const chunks = [tone(300, 0.003), tone(900, 0.1), tone(300, 0.003), tone(500, 0.06), tone(200, 0.003)]

  it('measures duration and ~100 ms frame levels across chunk boundaries', () => {
    const profile = prerollProfile(chunks, 16_000, 1)
    expect(profile.durationMs).toBeCloseTo(2_200)
    expect(profile.frames).toHaveLength(22)
    expect(profile.frames[0]).toBeCloseTo(0.003, 3)
    expect(profile.frames[5]).toBeCloseTo(0.1, 3)
  })

  it('takes the room floor only from before the keyword', () => {
    const profile = prerollProfile(chunks, 16_000, 1)
    expect(roomFloorBefore(profile, 1_200)).toBeCloseTo(0.003, 3)
    // A pre-roll that does not reach back before the keyword has no floor.
    expect(roomFloorBefore(profile, 900)).toBe(Infinity)
  })

  it('finds the end of speech after the keyword, or null when there is none', () => {
    const profile = prerollProfile(chunks, 16_000, 1)
    expect(lastVoicedAfter(profile, 1_300, 0.02)).toBe(2_000)
    expect(lastVoicedAfter(profile, 2_000, 0.02)).toBeNull()
  })
})
