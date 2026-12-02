// `WakePreroll` — the shared retention buffer used by `AzureKeywordDetector`.
// Checks the arm/retain/take lifecycle, and that the read-back is processed
// exactly like the live mic so the handover is seamless.

import { describe, expect, it } from 'vitest'

import { downsampleTo, floatToPcm16Base64 } from '../pcm'
import { WakePreroll } from './preroll'

const MIC_RATE = 48_000
const BATCH = 4_800 // the capture worklet's ~100 ms batch

/** `seconds` of 100 ms native-rate batches, each a distinct ramp. */
function batches(seconds: number): Float32Array[] {
  return Array.from({ length: Math.round(seconds * 10) }, (_, b) =>
    Float32Array.from({ length: BATCH }, (_, i) => Math.sin((b * BATCH + i) * 0.01) * 0.3),
  )
}
const pcm16Samples = (base64: string) => atob(base64).length / 2

describe('WakePreroll', () => {
  it('retains only while armed, and take() drains + stops retaining', () => {
    const preroll = new WakePreroll()
    for (const b of batches(1)) preroll.write(b, MIC_RATE) // dropped — not armed yet
    expect(preroll.retainingAudio).toBe(false)

    preroll.arm()
    expect(preroll.retainingAudio).toBe(true)
    for (const b of batches(1)) preroll.write(b, MIC_RATE)
    preroll.markFired(performance.now())

    expect(preroll.take(24_000).length).toBeGreaterThan(0)
    expect(preroll.retainingAudio).toBe(false)
    expect(preroll.take()).toEqual([]) // drained
  })

  it('reads back the ~1.2 s lead as whole batches at the provider rate', () => {
    const preroll = new WakePreroll()
    preroll.arm()
    for (const b of batches(3)) preroll.write(b, MIC_RATE)
    preroll.markFired(performance.now())

    const total = preroll.take(24_000).reduce((n, c) => n + pcm16Samples(c), 0)
    expect(total).toBe(12 * (BATCH / 2)) // 12 whole 100 ms batches, 48k → 24k
  })

  it('converts each batch exactly as MicCapture does, so the live mic follows on seamlessly', () => {
    const preroll = new WakePreroll()
    preroll.arm()
    const fed = batches(2)
    for (const b of fed) preroll.write(b, MIC_RATE)
    preroll.markFired(performance.now())

    const got = preroll.take(24_000).join('')
    const lead = fed.slice(-12) // the batches covering the 1.2 s lead
    const parts = lead.map((b) => downsampleTo(b, MIC_RATE, 24_000))
    const joined = new Float32Array(parts.reduce((n, p) => n + p.length, 0))
    let at = 0
    for (const p of parts) {
      joined.set(p, at)
      at += p.length
    }
    const chunk = 24_000 / 4
    let expected = ''
    for (let i = 0; i < joined.length; i += chunk) expected += floatToPcm16Base64(joined.subarray(i, i + chunk))
    expect(got).toBe(expected)
  })

  it('keeps at most four seconds', () => {
    const preroll = new WakePreroll()
    preroll.arm()
    for (const b of batches(10)) preroll.write(b, MIC_RATE)
    preroll.markFired(performance.now() - 60_000) // long ago: ask for everything
    const total = preroll.take(24_000).reduce((n, c) => n + pcm16Samples(c), 0)
    expect(total).toBe(40 * (BATCH / 2))
  })

  it('clear() drops audio without reading it back', () => {
    const preroll = new WakePreroll()
    preroll.arm()
    for (const b of batches(1)) preroll.write(b, MIC_RATE)
    preroll.clear()
    expect(preroll.retainingAudio).toBe(false)
    expect(preroll.take()).toEqual([])
  })
})
