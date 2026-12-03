import { describe, expect, it } from 'vitest'

import { floatToPcm16Base64 } from './pcm'
import { TurnAudio } from './turnAudio'

const chunk = (n: number) => floatToPcm16Base64(new Float32Array(n).fill(0.5))

describe('TurnAudio', () => {
  it('concatenates pre-roll then mic chunks and records the boundary', () => {
    const audio = new TurnAudio()
    audio.begin(16_000)
    audio.append(chunk(3), 'preroll')
    audio.append(chunk(2), 'preroll')
    audio.append(chunk(4), 'mic')
    const clip = audio.clip()
    expect(clip?.samples.length).toBe(9)
    expect(clip?.prerollSamples).toBe(5)
    expect(clip?.chunkOffsets).toEqual([0, 3, 5])
    expect(clip?.sampleRate).toBe(16_000)
  })

  it('starts empty on each turn', () => {
    const audio = new TurnAudio()
    audio.begin(16_000)
    audio.append(chunk(3), 'mic')
    audio.begin(24_000)
    expect(audio.clip()).toBeNull()
  })

  it('caps a runaway turn', () => {
    const audio = new TurnAudio()
    audio.begin(100)
    for (let i = 0; i < 40; i++) audio.append(chunk(100), 'mic')
    expect(audio.clip()?.samples.length).toBe(3_000)
  })
})
