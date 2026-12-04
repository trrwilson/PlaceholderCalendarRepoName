import { useEffect, useState } from 'react'

import type { WakeReviewItem, WakeReviewSnapshot } from './types'

export function isWakeReviewSnapshot(value: unknown): value is WakeReviewSnapshot {
  const snap = value as WakeReviewSnapshot | null
  return !!snap && Array.isArray(snap.recent) && Array.isArray(snap.queue)
}

/** Probe once whether the backend serves wake review; the dock hides the tab otherwise. */
export function useWakeReviewAvailable(apiBaseUrl: string): boolean {
  const [available, setAvailable] = useState(false)
  useEffect(() => {
    let live = true
    fetch(`${apiBaseUrl}/api/voice/wake/review`)
      .then(async (response) => (response.ok ? response.json() : null))
      .then((body) => { if (live) setAvailable(isWakeReviewSnapshot(body)) })
      .catch(() => { if (live) setAvailable(false) })
    return () => { live = false }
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
