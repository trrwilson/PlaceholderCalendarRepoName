import { useEffect, useState } from 'react'

import type { WakeReviewItem, WakeReviewSnapshot } from './types'

export function isWakeReviewSnapshot(value: unknown): value is WakeReviewSnapshot {
  const snap = value as WakeReviewSnapshot | null
  return !!snap && Array.isArray(snap.recent) && Array.isArray(snap.queue)
}

/** Re-probed on a timer (not once at load): a probe that lands while the
 * backend is still restarting must not hide the tab until the next reload. */
export const WAKE_REVIEW_PROBE_MS = 30_000

/** Whether the backend serves wake review; the dock hides the tab otherwise. */
export function useWakeReviewAvailable(apiBaseUrl: string): boolean {
  const [available, setAvailable] = useState(false)
  useEffect(() => {
    let live = true
    const probe = () => {
      fetch(`${apiBaseUrl}/api/voice/wake/review`)
        .then(async (response) => (response.ok ? response.json() : null))
        .then((body) => { if (live) setAvailable(isWakeReviewSnapshot(body)) })
        .catch(() => { if (live) setAvailable(false) })
    }
    probe()
    const timer = window.setInterval(probe, WAKE_REVIEW_PROBE_MS)
    return () => { live = false; window.clearInterval(timer) }
  }, [apiBaseUrl])
  return available
}

/** Keep clips judged during this visit, at their place, even once the server
 * stops listing them as needing review. */
export function mergeQueue(previous: WakeReviewItem[], server: WakeReviewItem[], judged: ReadonlySet<string>): WakeReviewItem[] {
  const byId = new Map(server.map((item) => [item.id, item]))
  const kept = previous.filter((item) => judged.has(item.id) && !byId.has(item.id))
  return [...server, ...kept].sort((a, b) => (a.id < b.id ? 1 : a.id > b.id ? -1 : 0))
}
