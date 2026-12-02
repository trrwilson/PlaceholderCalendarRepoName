// Best-effort voice diagnostics to the backend voice trace
// (`POST /api/voice/debug/mic` → a `mic: <event> {…}` line in voice-trace.log).
// Used for mic-stream events and openWakeWord scores, so a kiosk problem can be
// read after the fact instead of only from the browser console. A failed POST
// is dropped.

export type DiagnosticDetails = Record<string, string | number | boolean | null>

export function postVoiceDiagnostic(apiBaseUrl: string, event: string, details: DiagnosticDetails): void {
  const url = `${apiBaseUrl.replace(/\/$/, '')}/api/voice/debug/mic`
  void fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ event, details }),
  }).catch(() => {})
}

/** One stage-1 wake candidate (+ audio, kept only while the backend capture
 *  window is open) → `POST /api/voice/wake/candidate`. Best effort, like above. */
export function postWakeCandidate(
  apiBaseUrl: string,
  candidate: { provider: string; peak: number; threshold: number; fired: boolean; pcm: string },
): void {
  const url = `${apiBaseUrl.replace(/\/$/, '')}/api/voice/wake/candidate`
  void fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(candidate),
  }).catch(() => {})
}

/** Aggregates a detector's per-frame scores into one report per second, sent
 *  only when the second's peak reaches `floor` — near-misses and hits, not the
 *  idle room. */
export class WakeScoreReporter {
  private peak = 0
  private windowStart: number | null = null
  private readonly send: (peak: number) => void
  private readonly floor: number
  private readonly windowMs: number

  constructor(send: (peak: number) => void, floor = 0.3, windowMs = 1_000) {
    this.send = send
    this.floor = floor
    this.windowMs = windowMs
  }

  score(value: number, now: number = performance.now()): void {
    if (this.windowStart === null) this.windowStart = now
    if (value > this.peak) this.peak = value
    if (now - this.windowStart < this.windowMs) return
    if (this.peak >= this.floor) this.send(this.peak)
    this.peak = 0
    this.windowStart = now
  }
}
