import { describe, expect, it } from 'vitest'

import { LevelHighPass } from './levelFilter'

function sine(hz: number, ms = 500, rate = 16_000): Float32Array {
  const out = new Float32Array((rate * ms) / 1000)
  for (let i = 0; i < out.length; i += 1) out[i] = 0.1 * Math.sin((2 * Math.PI * hz * i) / rate)
  return out
}

/** RMS over the second half, once the filter has settled. */
function settledRms(hz: number): number {
  const filter = new LevelHighPass(16_000)
  const tone = sine(hz)
  filter.rms(tone.subarray(0, tone.length / 2))
  return filter.rms(tone.subarray(tone.length / 2))
}

describe('LevelHighPass', () => {
  const unfiltered = 0.1 / Math.SQRT2

  it('strips room hum below the corner', () => {
    expect(settledRms(126)).toBeLessThan(unfiltered * 0.05)
    expect(settledRms(180)).toBeLessThan(unfiltered * 0.15)
  })

  it('passes the speech band', () => {
    expect(settledRms(1_000)).toBeGreaterThan(unfiltered * 0.97)
    expect(settledRms(600)).toBeGreaterThan(unfiltered * 0.9)
  })
})
