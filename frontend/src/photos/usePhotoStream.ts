import { useCallback, useEffect, useState } from 'react'

import { useAppSocket } from '../realtime/useAppSocket'
import type { PhotoStreamMessage, PhotoStreamSnapshot } from './types'

const DISABLED: PhotoStreamSnapshot = { enabled: false, status: 'disabled', photos: [], last_sync: null, detail: null }

const isSnapshot = (value: unknown): value is PhotoStreamSnapshot =>
  !!value && typeof value === 'object' && Array.isArray((value as PhotoStreamSnapshot).photos)

/**
 * The household photo stream. The backend owns the OneDrive mirror and pushes a
 * full snapshot on `/api/ws` after any sync that changed it; this hook
 * reconciles from `GET /api/photos` whenever the socket (re)opens, the same
 * shape as `useCameraActivity`. See docs/photo-stream-plan.md.
 */
export function usePhotoStream(apiBaseUrl: string): PhotoStreamSnapshot {
  const [snapshot, setSnapshot] = useState<PhotoStreamSnapshot>(DISABLED)

  const refresh = useCallback(async () => {
    try {
      const response = await fetch(`${apiBaseUrl}/api/photos`)
      if (!response.ok) return
      const data: unknown = await response.json()
      if (isSnapshot(data)) setSnapshot(data)
    } catch {
      // Offline: keep the last known state.
    }
  }, [apiBaseUrl])

  useEffect(() => {
    void refresh()
  }, [refresh])

  useAppSocket(apiBaseUrl, {
    onOpen: () => void refresh(),
    onMessage: (data) => {
      const message = data as unknown as PhotoStreamMessage
      if (message.type === 'photos' && isSnapshot(message.photos)) setSnapshot(message.photos)
    },
  })

  return snapshot
}

/** URL for one cached photo; `version` busts the browser cache when it changes.
 * `thumb` asks for the small browser-grid rendition (the backend falls back to
 * the full image when it can't make one). */
export function photoUrl(apiBaseUrl: string, id: string, version: string, thumb = false): string {
  return `${apiBaseUrl}/api/photos/${encodeURIComponent(id)}?v=${encodeURIComponent(version)}${thumb ? '&size=thumb' : ''}`
}

/** Hide/show one photo in the slideshow (a kiosk-local override; the source
 * folder is untouched). The pushed snapshot carries the result; this only
 * reports whether the backend accepted it (423 while privacy-locked). */
export async function setPhotoHidden(apiBaseUrl: string, id: string, hidden: boolean): Promise<boolean> {
  try {
    const response = await fetch(`${apiBaseUrl}/api/photos/${encodeURIComponent(id)}/override`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hidden }),
    })
    return response.ok
  } catch {
    return false
  }
}
