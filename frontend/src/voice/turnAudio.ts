// The audio the current turn sent to the provider — wake pre-roll, then the live
// mic — kept so a tool can re-transcribe what the person actually said with a
// different recogniser. `add_note` is the first consumer: the speech-to-speech
// model's `text` argument is its own rendition of the dictation, and a second
// pass over the same samples (e.g. the notes STT provider) may be needed to get
// it verbatim.
//
// Always on and independent of `debugRecorder` (which is opt-in and persists to
// disk); this lives only in memory for the one turn. Each chunk's sample offset
// is kept so a consumer can cut the clip down — e.g. drop the pre-roll's
// keyword, or keep only audio after the transcript's "a note that says".

import { base64ToPcm16 } from './pcm'

const MAX_TURN_SECONDS = 30

export interface TurnAudioClip {
  sampleRate: number
  samples: Int16Array
  /** Samples in `samples` that came from the wake pre-roll (0 for push-to-talk). */
  prerollSamples: number
  /** Start offset (in samples) of each chunk, in send order. */
  chunkOffsets: number[]
}

export class TurnAudio {
  private sampleRate = 16_000
  private chunks: Int16Array[] = []
  private offsets: number[] = []
  private total = 0
  private preroll = 0

  begin(sampleRate: number): void {
    this.sampleRate = sampleRate
    this.chunks = []
    this.offsets = []
    this.total = 0
    this.preroll = 0
  }

  append(base64: string, kind: 'preroll' | 'mic'): void {
    if (this.total >= MAX_TURN_SECONDS * this.sampleRate) return
    let samples: Int16Array
    try {
      samples = base64ToPcm16(base64)
    } catch {
      return
    }
    if (!samples.length) return
    this.offsets.push(this.total)
    this.chunks.push(samples)
    this.total += samples.length
    if (kind === 'preroll') this.preroll = this.total
  }

  /** A copy of everything captured so far, or null if nothing was. */
  clip(): TurnAudioClip | null {
    if (!this.total) return null
    const samples = new Int16Array(this.total)
    this.chunks.forEach((chunk, index) => samples.set(chunk, this.offsets[index]))
    return {
      sampleRate: this.sampleRate,
      samples,
      prerollSamples: this.preroll,
      chunkOffsets: [...this.offsets],
    }
  }
}
