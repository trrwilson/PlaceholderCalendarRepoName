// The pre-roll retention state machine — the part of `OpenWakeWordDetector` that
// does not need the ONNX models. The keyword-spotting maths is validated on
// hardware (see the file header and docs/wake-word-model-training-notes.md).

import { describe, expect, it } from 'vitest'

import type { WakeCandidate } from './detector'
import { OpenWakeWordDetector } from './openWakeWord'
import { WAKE_SAMPLE_RATE } from './ringBuffer'

/** Reach the members `start()` would normally set up, without loading a model. */
interface Internals {
  running: boolean
  retaining: boolean
  fireAt: number
  onAudio(frame: Float32Array, sampleRate: number): void
}

function makeDetector(): { detector: OpenWakeWordDetector; internals: Internals } {
  const detector = new OpenWakeWordDetector(
    {
      provider: 'openwakeword',
      apiBaseUrl: 'http://api.test',
      modelPath: '/wake.onnx',
      modelsBaseUrl: '/models',
      threshold: 0.5,
      cooldownMs: 2_000,
    },
    {} as never,
  )
  const internals = detector as unknown as Internals
  internals.running = true
  internals.retaining = true
  return { detector, internals }
}

/** `seconds` of constant-value mono 16 kHz audio. */
function tone(seconds: number, value = 0.3): Float32Array {
  return new Float32Array(Math.round(seconds * WAKE_SAMPLE_RATE)).fill(value)
}

/** PCM16 sample count carried by a base64 chunk. */
function sampleCount(base64: string): number {
  return atob(base64).length / 2
}

describe('OpenWakeWordDetector pre-roll retention', () => {
  it('keeps retaining while suspended, so the command spoken during connect survives', () => {
    const { detector, internals } = makeDetector()
    // Fired 2 s ago: `takeRetainedAudio` reads back up to sinceFire + 1.2 s.
    internals.fireAt = performance.now() - 2_000

    internals.onAudio(tone(1, 0.3), WAKE_SAMPLE_RATE) // run-up to the phrase
    detector.suspend() // a turn opened — inference stops
    internals.onAudio(tone(1, 0.6), WAKE_SAMPLE_RATE) // "...what's on today" during setup

    const chunks = detector.takeRetainedAudio(WAKE_SAMPLE_RATE)
    const total = chunks.reduce((n, c) => n + sampleCount(c), 0)
    // Both writes are present (~2 s) — not just the ~1 s before suspend.
    expect(total).toBeGreaterThan(WAKE_SAMPLE_RATE * 1.5)
  })

  it('stops retaining once the pre-roll is taken, until resume re-arms it', () => {
    const { detector, internals } = makeDetector()
    internals.fireAt = performance.now() - 2_000
    internals.onAudio(tone(1), WAKE_SAMPLE_RATE)
    detector.suspend()

    detector.takeRetainedAudio(WAKE_SAMPLE_RATE)
    expect(internals.retaining).toBe(false)

    internals.onAudio(tone(1), WAKE_SAMPLE_RATE)
    expect(detector.takeRetainedAudio(WAKE_SAMPLE_RATE)).toEqual([])

    detector.resume()
    expect(internals.retaining).toBe(true)
  })
})

describe('OpenWakeWordDetector stage-1 candidates', () => {
  interface CandidateInternals extends Internals {
    handlers: { onCandidate: (c: WakeCandidate) => void } | null
    trackCandidate(score: number, now: number, fires: boolean): string | undefined
  }

  function withCandidates(candidateThreshold?: number) {
    const detector = new OpenWakeWordDetector(
      {
        provider: 'openwakeword',
        apiBaseUrl: 'http://api.test',
        modelPath: '/wake.onnx',
        modelsBaseUrl: '/models',
        threshold: 0.8,
        cooldownMs: 2_000,
        candidateThreshold,
      },
      {} as never,
    )
    const internals = detector as unknown as CandidateInternals
    internals.running = true
    internals.retaining = true
    const seen: WakeCandidate[] = []
    internals.handlers = { onCandidate: (c) => seen.push(c) }
    internals.onAudio(tone(3, 0.2), WAKE_SAMPLE_RATE)
    return { internals, seen }
  }

  it('reports one candidate per episode, with its peak and ~2.5 s of audio', () => {
    const { internals, seen } = withCandidates(0.3)
    const scores = [0.1, 0.35, 0.6, 0.4, 0.1, 0.1]
    scores.forEach((s, i) => internals.trackCandidate(s, i * 80, false))
    expect(seen).toHaveLength(0) // still within the 240 ms hang
    internals.trackCandidate(0.1, 480, false)
    expect(seen).toHaveLength(1)
    expect(seen[0].peak).toBe(0.6)
    expect(seen[0].fired).toBe(false)
    expect(seen[0].id).toMatch(/^[0-9a-f]{12}$/)
    expect(seen[0].scores).toEqual([0.35, 0.6, 0.4, 0.1, 0.1, 0.1])
    expect(sampleCount(seen[0].pcm)).toBe(WAKE_SAMPLE_RATE * 2.5)
  })

  it('closes the episode at once on a fire', () => {
    const { internals, seen } = withCandidates(0.3)
    internals.trackCandidate(0.5, 0, false)
    const firedId = internals.trackCandidate(0.9, 80, true)
    expect(seen.map((c) => [c.peak, c.fired])).toEqual([[0.9, true]])
    // The fire's WakeEvent carries the same id, so the turn can name its clip.
    expect(firedId).toBe(seen[0].id)
    internals.trackCandidate(0.5, 160, false)
    internals.trackCandidate(0.9, 240, true)
    expect(seen[1].id).not.toBe(seen[0].id)
  })

  it('reports nothing without a candidate threshold', () => {
    const { internals, seen } = withCandidates(undefined)
    for (let i = 0; i < 10; i += 1) internals.trackCandidate(i < 5 ? 0.9 : 0, i * 80, false)
    expect(seen).toHaveLength(0)
  })
})
