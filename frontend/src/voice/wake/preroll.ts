// Shared pre-roll buffer for the wake-word detectors.
//
// After a detector fires, opening the voice session takes a few seconds (token
// fetch, lazy SDK, socket). Audio only reaches the provider once that session is
// live, but the person is usually already talking ("Mission Control, what's on
// tomorrow?"). The detector keeps writing recent mic batches here while armed;
// `useVoiceSession` drains them into the session right after connect, then hands
// over to the live microphone.
//
// The batches are kept at the mic's native rate and converted at read-back with
// the *same* per-batch `downsampleTo` that `MicCapture` applies to live audio.
// The provider then receives one uniformly processed stream joined on a batch
// boundary. (Holding 16 kHz and resampling up to 24 kHz gave the pre-roll and
// the live mic different processing, and the word straddling the join — usually
// the command's key word, "stop the ti|mer" — came out garbled: 2026-12-01.)
//
// `OpenWakeWordDetector` keeps its own inline copy of the older 16 kHz logic,
// entangled with its ONNX feature pipeline.

import { downsampleTo } from '../pcm'
import { floatToPcm16Base64, WAKE_PREROLL_LEAD_MS, WAKE_SAMPLE_RATE } from './ringBuffer'

/** Seconds of audio retained around an activation. Matches `openWakeWord.ts`. */
const PREROLL_SECONDS = 4

interface Batch {
  data: Float32Array
  rate: number
}

export class WakePreroll {
  private batches: Batch[] = []
  private heldSeconds = 0
  private retaining = false
  private firedAt = 0

  /** Start (or restart) capturing. Clears whatever was held. */
  arm(): void {
    this.drop()
    this.firedAt = 0
    this.retaining = true
  }

  /** True while frames written with {@link write} are being kept. */
  get retainingAudio(): boolean {
    return this.retaining
  }

  /** Feed one mic batch at its native rate, exactly as `MicSource` delivers it. */
  write(frame: Float32Array, sampleRate: number): void {
    if (!this.retaining || frame.length === 0) return
    // Copy: the capture worklet may reuse the buffer it hands to listeners.
    this.batches.push({ data: frame.slice(), rate: sampleRate })
    this.heldSeconds += frame.length / sampleRate
    while (this.batches.length > 1) {
      const oldest = this.batches[0]
      const oldestSeconds = oldest.data.length / oldest.rate
      if (this.heldSeconds - oldestSeconds < PREROLL_SECONDS) break
      this.batches.shift()
      this.heldSeconds -= oldestSeconds
    }
  }

  /** Record the `performance.now()` of the wake fire, for the read-back lead. */
  markFired(at: number): void {
    this.firedAt = at
  }

  /**
   * The run-up to and start of the command, as base64 PCM16 chunks at
   * `targetRate` Hz (the provider's input rate). Whole batches only, so the next
   * live batch follows on seamlessly. Empties the buffer and stops retaining
   * until the next {@link arm}.
   */
  take(targetRate: number = WAKE_SAMPLE_RATE): string[] {
    const sinceFire = this.firedAt ? (performance.now() - this.firedAt) / 1000 : 0
    const want = Math.min(PREROLL_SECONDS, sinceFire + WAKE_PREROLL_LEAD_MS / 1000)
    let start = this.batches.length
    let seconds = 0
    // 20 ms slack: never pull in a whole extra 100 ms batch for a few ms of timing.
    while (start > 0 && seconds < want - 0.02) {
      start -= 1
      seconds += this.batches[start].data.length / this.batches[start].rate
    }
    const picked = this.batches.slice(start)
    this.drop()
    this.retaining = false
    if (!picked.length) return []

    const converted = picked.map((batch) => downsampleTo(batch.data, batch.rate, targetRate))
    const total = converted.reduce((n, part) => n + part.length, 0)
    const samples = new Float32Array(total)
    let offset = 0
    for (const part of converted) {
      samples.set(part, offset)
      offset += part.length
    }
    const chunkSize = Math.round(targetRate / 4)
    const out: string[] = []
    for (let i = 0; i < samples.length; i += chunkSize) {
      out.push(floatToPcm16Base64(samples.subarray(i, i + chunkSize)))
    }
    return out
  }

  /** Drop everything without reading it back. */
  clear(): void {
    this.drop()
    this.retaining = false
    this.firedAt = 0
  }

  private drop(): void {
    this.batches = []
    this.heldSeconds = 0
  }
}
