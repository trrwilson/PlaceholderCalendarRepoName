import { afterEach, describe, expect, it, vi } from 'vitest'

import { WakeScoreReporter, postFalseWake, postWakeCandidate } from './diagnostics'

describe('wake candidate posts', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('sends the candidate id and score curve, and labels a false wake by id', () => {
    const fetchMock = vi.fn(async () => ({ ok: true }) as Response)
    vi.stubGlobal('fetch', fetchMock as unknown as typeof fetch)
    postWakeCandidate('http://k/', {
      provider: 'openwakeword',
      peak: 0.9,
      threshold: 0.65,
      fired: true,
      pcm: '',
      id: 'abc123',
      scores: [0.4, 0.9],
    })
    postFalseWake('http://k', 'abc123')
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
    expect(calls[0][0]).toBe('http://k/api/voice/wake/candidate')
    expect(JSON.parse(String(calls[0][1].body))).toMatchObject({ id: 'abc123', scores: [0.4, 0.9] })
    expect(calls[1][0]).toBe('http://k/api/voice/wake/label')
    expect(JSON.parse(String(calls[1][1].body))).toEqual({ label: 'false_wake', candidate_id: 'abc123' })
  })
})

describe('WakeScoreReporter', () => {
  it("reports each second's peak only when it reaches the floor", () => {
    const sent: number[] = []
    const r = new WakeScoreReporter((peak) => sent.push(peak), 0.3, 1_000)
    // second 1: idle room
    for (let t = 0; t <= 1_000; t += 80) r.score(0.01, t)
    // second 2: a near-miss peaking at 0.62
    for (let t = 1_080; t <= 2_200; t += 80) r.score(t === 1_400 ? 0.62 : 0.05, t)
    expect(sent).toEqual([0.62])
  })
})
