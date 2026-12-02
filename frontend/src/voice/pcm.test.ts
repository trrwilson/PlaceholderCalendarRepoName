import { describe, expect, it } from 'vitest'

import { convertRate } from './pcm'

describe('convertRate', () => {
  const second = (rate: number) => new Float32Array(rate).map((_, i) => Math.sin(i / 10))

  it('upsamples a 16 kHz frame to 24 kHz (1.5x the samples), never passing it through', () => {
    // The 2026-12-01 bug: a 16 kHz mic context's audio went out unchanged as "24 kHz".
    expect(convertRate(second(16_000), 16_000, 24_000)).toHaveLength(24_000)
  })

  it('downsamples 48 kHz to 24 kHz and leaves a matching rate alone', () => {
    expect(convertRate(second(48_000), 48_000, 24_000)).toHaveLength(24_000)
    const same = second(24_000)
    expect(convertRate(same, 24_000, 24_000)).toBe(same)
  })
})
