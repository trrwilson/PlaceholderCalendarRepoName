// High-pass for the *level* the turn logic reads, never the audio a provider
// hears. Room hum (a fan or compressor at ~126/253 Hz, mains at 180 Hz) sits
// under 300 Hz, reads loud full-band while sounding quiet, and held speech only
// 2-3x above the floor on the far-field array. Cutting it before the RMS
// roughly doubled that margin on the 2026-12-07 captures; speech reads ~0.8x.

/** Corner frequency of the level high-pass. */
export const LEVEL_HIGHPASS_HZ = 300

/** One RBJ high-pass biquad section, with its own state. */
class Biquad {
  private b0: number
  private b1: number
  private b2: number
  private a1: number
  private a2: number
  private x1 = 0
  private x2 = 0
  private y1 = 0
  private y2 = 0

  constructor(sampleRate: number, cornerHz: number, q: number) {
    const w0 = (2 * Math.PI * cornerHz) / sampleRate
    const alpha = Math.sin(w0) / (2 * q)
    const cos = Math.cos(w0)
    const a0 = 1 + alpha
    this.b0 = (1 + cos) / 2 / a0
    this.b1 = -(1 + cos) / a0
    this.b2 = this.b0
    this.a1 = (-2 * cos) / a0
    this.a2 = (1 - alpha) / a0
  }

  step(x: number): number {
    const y = this.b0 * x + this.b1 * this.x1 + this.b2 * this.x2 - this.a1 * this.y1 - this.a2 * this.y2
    this.x2 = this.x1
    this.x1 = x
    this.y2 = this.y1
    this.y1 = y
    return y
  }
}

/** 4th-order Butterworth high-pass (two biquads), streaming across calls. */
export class LevelHighPass {
  private readonly sections: Biquad[]

  constructor(sampleRate: number, cornerHz: number = LEVEL_HIGHPASS_HZ) {
    this.sections = [new Biquad(sampleRate, cornerHz, 0.5412), new Biquad(sampleRate, cornerHz, 1.3066)]
  }

  /** Filtered sample. */
  step(x: number): number {
    let y = x
    for (const section of this.sections) y = section.step(y)
    return y
  }

  /** RMS of `samples` after the high-pass. */
  rms(samples: ArrayLike<number>): number {
    if (!samples.length) return 0
    let sum = 0
    for (let i = 0; i < samples.length; i += 1) {
      const y = this.step(samples[i])
      sum += y * y
    }
    return Math.sqrt(sum / samples.length)
  }
}
