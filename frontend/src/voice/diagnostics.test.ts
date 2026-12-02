import { describe, expect, it } from 'vitest'

import { WakeScoreReporter } from './diagnostics'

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
